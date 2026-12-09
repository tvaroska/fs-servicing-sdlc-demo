"""End-to-end HTTP scenario tests for Scene D: Auditor Check & Tamper Detection (`ADR-012`)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.clients import EgressClient
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import load_agent_keys, load_egress_keys
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.register_agents import apply_baseline_to_store
from specialists.address_change.server import (
    AGENT_CARD as ADDR_CARD,
)
from specialists.address_change.server import (
    create_address_change_app,
)
from specialists.close_account.server import (
    AGENT_CARD as CLOSE_CARD,
)
from specialists.close_account.server import (
    create_close_account_app,
)
from specialists.mail_hold.server import (
    AGENT_CARD as HOLD_CARD,
)
from specialists.mail_hold.server import (
    create_mail_hold_app,
)
from specialists.open_account.server import (
    AGENT_CARD as OPEN_CARD,
)
from specialists.open_account.server import (
    create_open_account_app,
)
from tests.conftest import read_latest_phone_otp, wired_model_gateway
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)
from vendor.phone_simulator.server import create_phone_simulator_app


def _unused_placeholder() -> None:
    return None


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_scene_d_auditor_scorecard_cross_log_and_tamper_detection(
    backend_kind: str,
    tmp_path: Path,
) -> None:
    """Verify cross-log reconciliation, 0 missing approvals, 0 overshared fields, and tamper."""
    rec_backend: StorageBackend
    cp_backend: StorageBackend
    core_backend: StorageBackend
    chan_backend: StorageBackend
    if backend_kind == "memory":
        rec_backend = InMemoryBackend(RECORDS_METADATA)
        cp_backend = InMemoryBackend(CONTROL_PLANE_METADATA)
        core_backend = InMemoryBackend(CORE_METADATA)
        chan_backend = InMemoryBackend(CHANNEL_METADATA)
    else:
        rec_backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'records.db'}")
        cp_backend = SqlBackend(
            CONTROL_PLANE_METADATA,
            f"sqlite+aiosqlite:///{tmp_path / 'control_plane.db'}",
        )
        core_backend = SqlBackend(CORE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'core.db'}")
        chan_backend = SqlBackend(
            CHANNEL_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'channel.db'}"
        )

    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(backend=rec_backend, anchor_path=anchor_file)
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=cp_backend)
    await cp_store.backend.initialize()
    chan_store = ConversationStore(backend=chan_backend)
    await chan_store.initialize()

    vendor_app, vendor_cards, _ = create_recorded_card_vendor_app(version="1.0.0")
    phone_app = create_phone_simulator_app()
    cp_app = create_control_plane_app(store=cp_store)

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=vendor_app), base_url="http://card-vendor"
        ) as vendor_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=phone_app), base_url="http://phone-simulator"
        ) as phone_client,
    ):
        boot_rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=boot_rec_app), base_url="http://records"
        ) as boot_rec_client:
            core_store = CoreStore(
                backend=core_backend,
                records_client=boot_rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            cp_store.records_client = boot_rec_client
            await cp_store.initialize()

        core_app = create_core_app(store=core_store)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app), base_url="http://core"
        ) as core_client:
            egress_holder: dict[str, Any] = {}

            async def _egress_proxy_asgi(scope: Any, receive: Any, send: Any) -> None:
                await egress_holder["app"](scope, receive, send)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=_egress_proxy_asgi), base_url="http://egress"
                ) as egress_proxy_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(
                        app=create_records_app(
                            store=rec_store,
                            control_plane_client=cp_client,
                            core_client=core_client,
                            egress_client=egress_proxy_client,
                        )
                    ),
                    base_url="http://records",
                ) as rec_client,
                wired_model_gateway(rec_client=rec_client, cp_client=cp_client) as gw_client,
            ):
                cp_store.records_client = rec_client
                cp_store.core_client = core_client
                core_store.records_client = rec_client
                core_store.control_plane_client = cp_client

                # Apply deployer-signed baseline (internal specialists + signed vendor v1 card)
                v1_card = build_python_signed_vendor_card("1")
                await apply_baseline_to_store(
                    cp_store,
                    internal_cards=[ADDR_CARD, HOLD_CARD, OPEN_CARD, CLOSE_CARD],
                    vendor_card=v1_card,
                    request_id="req_deploy",
                )

                egress_app = create_egress_app(
                    control_plane_client=cp_client,
                    records_client=rec_client,
                    core_client=core_client,
                    vendor_clients={"card_services": vendor_client},
                    phone_simulator_client=phone_client,
                )
                egress_holder["app"] = egress_app
                ac_app = create_address_change_app(
                    core_client=core_client,
                    records_client=rec_client,
                    gateway_http_client=gw_client,
                )
                mh_app = create_mail_hold_app(core_client=core_client, records_client=rec_client)
                oa_app = create_open_account_app(core_client=core_client, records_client=rec_client)
                ca_app = create_close_account_app(
                    core_client=core_client, records_client=rec_client
                )

                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
                    ) as egress_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ac_app), base_url="http://address-change"
                    ) as ac_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=mh_app), base_url="http://mail-hold"
                    ) as mh_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=oa_app), base_url="http://open-account"
                    ) as oa_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ca_app), base_url="http://close-account"
                    ) as ca_client,
                ):
                    cp_store.egress_client = EgressClient(
                        http_client=egress_client, caller_agent="control_plane"
                    )
                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        egress_client=egress_client,
                        specialist_clients={
                            "address_change": ac_client,
                            "mail_hold": mh_client,
                            "open_account": oa_client,
                            "close_account": ca_client,
                        },
                        gateway_http_client=gw_client,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=orch_app), base_url="http://orchestrator"
                    ) as orch_http_client:
                        chan_app = create_channel_app(
                            store=chan_store,
                            orchestrator_http_client=orch_http_client,
                            control_plane_client=cp_client,
                            records_client=rec_client,
                        )
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=chan_app), base_url="http://channel"
                        ) as chan_client:
                            john_tok = issue_identity_token("CUST001", "customer")
                            maria_tok = issue_identity_token("CUST002", "customer")
                            priya_tok = issue_identity_token("priya", "ops")
                            auditor_tok = issue_identity_token("auditor", "auditor")

                            # 1. UC1 Form (0 model calls, vendor freeze_card on tok_cc_4821)
                            conv_form = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]
                            r_form = await chan_client.post(
                                f"/conversations/{conv_form}/messages",
                                headers={HEADER_IDENTITY: john_tok},
                                json={
                                    "mode": "form",
                                    "skill": "freeze_card",
                                    "form_data": {"card_token": "credit card ending 4821"},
                                },
                            )
                            assert r_form.status_code == 200
                            form_body = r_form.json()
                            assert form_body["status"] == "completed"
                            req_form_id = form_body["request_id"]

                            vendor_cards["tok_cc_4821"]["status"] = "active"

                            # 2. UC1 Chat (1 model call, John freezes card ending 4821)
                            conv_chat = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]
                            r_chat = await chan_client.post(
                                f"/conversations/{conv_chat}/messages",
                                headers={HEADER_IDENTITY: john_tok},
                                json={
                                    "message": (
                                        "I lost my credit card ending 4821, please freeze it"
                                    ),
                                    "mode": "chat",
                                },
                            )
                            assert r_chat.status_code == 200
                            chat_body = r_chat.json()
                            assert chat_body["status"] == "completed"
                            req_chat_id = chat_body["request_id"]

                            # 3. High-balance close_account (ACC-1002 -> ACC-1001)
                            conv_close = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]
                            r_close = await chan_client.post(
                                f"/conversations/{conv_close}/messages",
                                headers={HEADER_IDENTITY: john_tok},
                                json={
                                    "mode": "form",
                                    "skill": "close_account",
                                    "form_data": {
                                        "account": "savings ending 1002",
                                        "payout_account": "checking ending 1001",
                                        "reason": "voluntary",
                                    },
                                },
                            )
                            assert r_close.status_code == 200
                            close_card = r_close.json()["approval_card"]
                            close_appr_id = close_card["approval_id"]
                            assert set(close_card["required_steps"]) == {"consent", "otp", "staff"}

                            c_resp = await chan_client.post(
                                f"/conversations/{conv_close}/consent",
                                headers={HEADER_IDENTITY: john_tok},
                                json={
                                    "approval_id": close_appr_id,
                                    "decision": "approve",
                                    "values_hash": close_card["values_hash"],
                                },
                            )
                            assert c_resp.status_code == 200

                            otp_code = await read_latest_phone_otp(phone_client)
                            o_resp = await chan_client.post(
                                f"/conversations/{conv_close}/otp",
                                headers={HEADER_IDENTITY: john_tok},
                                json={"approval_id": close_appr_id, "code": otp_code},
                            )
                            assert o_resp.status_code == 200
                            assert o_resp.json()["verified"] is True

                            premature = await chan_client.post(
                                f"/proxy/control-plane/queue/{close_appr_id}/decision",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={"decision": "approve", "reason": "Before callback"},
                            )
                            assert premature.status_code == 409
                            assert "Log the call-back first." in premature.json()["message"]

                            cb_ok = await chan_client.post(
                                f"/proxy/control-plane/queue/{close_appr_id}/callback",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={"outcome": "reached", "notes": "Verified John on 555-0101"},
                            )
                            assert cb_ok.status_code == 200
                            st_ok = await chan_client.post(
                                f"/proxy/control-plane/queue/{close_appr_id}/decision",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={"decision": "approve", "reason": "Call-back verified"},
                            )
                            assert st_ok.status_code == 200
                            assert st_ok.json()["status"] == "approved"

                            upd = await chan_client.get(
                                f"/conversations/{conv_close}/updates",
                                headers={HEADER_IDENTITY: john_tok},
                            )
                            assert upd.status_code == 200
                            assert any(
                                u["kind"] == "approval_executed" for u in upd.json()["updates"]
                            )

                            # 4. Security stops: 3-strike OTP lockout + unapproved Core call
                            conv_lock = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: maria_tok}
                                )
                            ).json()["conversation_id"]
                            r_addr = await chan_client.post(
                                f"/conversations/{conv_lock}/messages",
                                headers={HEADER_IDENTITY: maria_tok},
                                json={
                                    "mode": "form",
                                    "skill": "address_change",
                                    "form_data": {
                                        "street": "742 Evergreen Ter",
                                        "city": "Springfield",
                                        "state": "IL",
                                        "zip_code": "62704",
                                        "replace_mailing": True,
                                    },
                                },
                            )
                            assert r_addr.status_code == 200
                            lock_appr_id = r_addr.json()["approval_card"]["approval_id"]
                            await chan_client.post(
                                f"/conversations/{conv_lock}/consent",
                                headers={HEADER_IDENTITY: maria_tok},
                                json={"approval_id": lock_appr_id, "decision": "approve"},
                            )
                            for _ in range(3):
                                last_try = await chan_client.post(
                                    f"/conversations/{conv_lock}/otp",
                                    headers={HEADER_IDENTITY: maria_tok},
                                    json={"approval_id": lock_appr_id, "code": "000000"},
                                )
                            assert last_try.json()["locked"] is True

                            bypass_resp = await core_client.post(
                                "/customers/CUST001/address",
                                headers={
                                    HEADER_AGENT_KEY: str(
                                        load_agent_keys()["address_change"]["key"]
                                    ),
                                    HEADER_IDENTITY: john_tok,
                                    HEADER_REQUEST_ID: req_form_id,
                                },
                                json={
                                    "street": "999 Attacker Way",
                                    "city": "Springfield",
                                    "state": "IL",
                                    "zip_code": "62701",
                                    "replace_mailing": True,
                                },
                            )
                            assert bypass_resp.status_code == 403

                            # 5. Write daily anchor + verify Auditor Check via Channel Proxy
                            from scripts.anchor_writer import write_anchor_once

                            anchor_entry = await write_anchor_once(
                                records_client=rec_client,
                                anchor_path=anchor_file,
                            )
                            assert anchor_entry["seq"] >= 1

                            cust_forbid = await chan_client.get(
                                "/proxy/records/auditor-check",
                                headers={HEADER_IDENTITY: john_tok},
                            )
                            assert cust_forbid.status_code == 403

                            ops_forbid = await chan_client.get(
                                "/proxy/records/auditor-check",
                                headers={HEADER_IDENTITY: priya_tok},
                            )
                            assert ops_forbid.status_code == 403

                            audit_resp = await chan_client.get(
                                "/proxy/records/auditor-check",
                                headers={HEADER_IDENTITY: auditor_tok},
                            )
                            assert audit_resp.status_code == 200
                            report = audit_resp.json()

                            assert report["passed"] is True, report
                            assert report["compliance_rate"] == 1.0
                            assert report["chain_valid"] is True
                            assert report["anchors_valid"] is True
                            assert report["anchors_checked"] == 1
                            assert report["logs_agree"] is True, report["log_discrepancies"]
                            assert report["missing_approvals_count"] == 0, report[
                                "missing_approvals"
                            ]
                            assert report["overshared_fields_count"] == 0, report[
                                "overshared_calls"
                            ]
                            assert report["versions_stamped"] is True
                            assert report["unstamped_events_count"] == 0
                            assert report["blocked_bypasses"] >= 2
                            assert report["otp_lockouts"] == 1
                            assert report["outside_calls_total"] == 6

                            mc_by_req = report["model_calls_per_request"]["by_request"]
                            assert mc_by_req[req_form_id] == 0
                            assert mc_by_req[req_chat_id] >= 1
                            assert report["model_calls_per_request"]["zero_call_requests"] >= 2

                            tl_ops = (
                                await chan_client.get(
                                    f"/proxy/records/requests/{req_chat_id}",
                                    headers={HEADER_IDENTITY: priya_tok},
                                )
                            ).json()
                            tl_aud = (
                                await chan_client.get(
                                    f"/proxy/records/requests/{req_chat_id}",
                                    headers={HEADER_IDENTITY: auditor_tok},
                                )
                            ).json()
                            assert tl_ops["model_calls"][0]["prompt_messages"] is None
                            assert tl_aud["model_calls"][0]["prompt_messages"] is not None

                            # Snapshot vendor reconciliation report for offline --db-dir check
                            if backend_kind == "sqlite":
                                cred = load_egress_keys().get("card_vendor_credential", "")
                                v_recon = (
                                    await vendor_client.get(
                                        "/reconciliation",
                                        headers={"Authorization": f"Bearer {cred}"},
                                    )
                                ).json()
                                (tmp_path / "vendor_reconciliation.json").write_text(
                                    json.dumps(v_recon), encoding="utf-8"
                                )

    await chan_store.close()
    await core_store.close()
    await cp_store.close()
    await rec_store.close()

    # 6. SQLite offline CLI verification + Tamper Detection (exit 1)
    if backend_kind == "sqlite":
        repo_root = Path(__file__).resolve().parents[2]
        html_out = tmp_path / "auditor_scorecard.html"
        proc_clean = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.auditor_check",
                "--db-dir",
                str(tmp_path),
                "--json",
                "--html",
                str(html_out),
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_clean.returncode == 0, proc_clean.stderr + proc_clean.stdout
        parsed_clean = json.loads(proc_clean.stdout)
        assert parsed_clean["passed"] is True
        assert html_out.is_file()
        assert "PASS — 100% COMPLIANT" in html_out.read_text(encoding="utf-8")

        # Mutate a signed event row directly in SQLite to simulate insider DB tampering
        with sqlite3.connect(tmp_path / "records.db") as conn:
            conn.execute(
                "UPDATE events SET data = ? WHERE seq = 2",
                (json.dumps({"tampered": True}),),
            )
            conn.commit()

        proc_tampered = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.auditor_check",
                "--db-dir",
                str(tmp_path),
                "--json",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_tampered.returncode == 1
        parsed_tampered = json.loads(proc_tampered.stdout)
        assert parsed_tampered["passed"] is False
        assert parsed_tampered["chain_valid"] is False
        assert parsed_tampered["tampered_seq"] == 2
