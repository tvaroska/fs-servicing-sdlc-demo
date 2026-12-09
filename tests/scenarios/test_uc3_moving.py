"""End-to-end HTTP scenario test for Use Case 3: 'I'm moving' (Build Plan §6, `ADR-012`)."""

from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY
from bank.common.keys import load_agent_keys
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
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
from tests.conftest import read_latest_phone_otp, wired_model_gateway, wired_phone_egress


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_uc3_moving_full_lifecycle(backend_kind: str, tmp_path: Path) -> None:
    """Run the complete Use Case 3 ('I'm moving') 3-step plan and verify all audit invariants."""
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
        rec_backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'rec.db'}")
        cp_backend = SqlBackend(CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'cp.db'}")
        core_backend = SqlBackend(CORE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'core.db'}")
        chan_backend = SqlBackend(CHANNEL_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'chan.db'}")

    rec_store = RecordsStore(backend=rec_backend, anchor_path=tmp_path / "anchors.log")
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=cp_backend)
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            core_store = CoreStore(
                backend=core_backend,
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                cp_store.records_client = rec_client
                cp_store.core_client = core_client
                await cp_store.initialize()
                await apply_baseline_to_store(
                    cp_store, internal_cards=[ADDR_CARD, HOLD_CARD, CLOSE_CARD]
                )

                chan_store = ConversationStore(backend=chan_backend)
                await chan_store.initialize()

                async with AsyncExitStack() as aux_stack:
                    egress_client, phone_client = await aux_stack.enter_async_context(
                        wired_phone_egress(
                            cp_client=cp_client,
                            rec_client=rec_client,
                            core_client=core_client,
                            cp_store=cp_store,
                        )
                    )
                    gw_client = await aux_stack.enter_async_context(
                        wired_model_gateway(rec_client=rec_client, cp_client=cp_client)
                    )
                    ac_app = create_address_change_app(
                        core_client=core_client,
                        records_client=rec_client,
                        gateway_http_client=gw_client,
                    )
                    mh_app = create_mail_hold_app(
                        core_client=core_client, records_client=rec_client
                    )
                    ca_app = create_close_account_app(
                        core_client=core_client, records_client=rec_client
                    )
                    ac_client = await aux_stack.enter_async_context(
                        httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=ac_app),
                            base_url="http://address-change",
                        )
                    )
                    mh_client = await aux_stack.enter_async_context(
                        httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=mh_app), base_url="http://mail-hold"
                        )
                    )
                    ca_client = await aux_stack.enter_async_context(
                        httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=ca_app),
                            base_url="http://close-account",
                        )
                    )
                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        egress_client=egress_client,
                        specialist_clients={
                            "address_change": ac_client,
                            "mail_hold": mh_client,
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
                            priya_tok = issue_identity_token("priya", "ops")
                            auditor_tok = issue_identity_token("auditor", "auditor")

                            conv_resp = await chan_client.post(
                                "/conversations", headers={HEADER_IDENTITY: john_tok}
                            )
                            assert conv_resp.status_code == 200
                            conv_id = conv_resp.json()["conversation_id"]

                            turn1 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={
                                        "message": (
                                            "I'm moving to 742 Evrgreen Ter, Springfeld, IL 62704 "
                                            "next week. Hold my mail for 30 days starting "
                                            "2026-03-16, and close my checking account and move "
                                            "the balance to savings."
                                        )
                                    },
                                )
                            ).json()
                            req_id = turn1["request_id"]
                            assert turn1["status"] == "input_required"
                            assert "apartment number" in turn1["response"]
                            assert "PO Box" in turn1["response"]

                            turn2 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={"message": "No apartment, keep the PO Box"},
                                )
                            ).json()
                            assert turn2["status"] == "input_required"
                            addr_card = turn2["approval_card"]
                            assert addr_card is not None
                            assert addr_card["action"] == "address_change"
                            assert addr_card["values"]["street"] == "742 Evergreen Ter"
                            assert addr_card["values"]["city"] == "Springfield"
                            assert addr_card["values"]["replace_mailing"] is False
                            assert addr_card["required_steps"] == ["consent", "otp"]
                            addr_appr_id = addr_card["approval_id"]

                            consent1 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/consent",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={
                                        "approval_id": addr_appr_id,
                                        "decision": "approve",
                                        "values_hash": addr_card["values_hash"],
                                    },
                                )
                            ).json()
                            assert consent1["approval"]["status"] == "pending"

                            wrong_otp = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/otp",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={"approval_id": addr_appr_id, "code": "000000"},
                                )
                            ).json()
                            assert wrong_otp["verified"] is False
                            assert wrong_otp["message"] == "That code didn't match. 2 tries left."

                            otp_code = await read_latest_phone_otp(phone_client)

                            right_otp = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/otp",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={"approval_id": addr_appr_id, "code": otp_code},
                                )
                            ).json()
                            assert right_otp["verified"] is True
                            orch_after_otp = right_otp["orchestrator"]
                            assert orch_after_otp is not None
                            assert orch_after_otp["status"] == "input_required"

                            assert len(orch_after_otp["receipts"]) == 2
                            assert [r["action"] for r in orch_after_otp["receipts"]] == [
                                "address_change",
                                "mail_hold",
                            ]
                            expected_hold_start = (date.today() + timedelta(days=7)).isoformat()
                            expected_hold_end = (date.today() + timedelta(days=37)).isoformat()
                            assert (
                                "Address updated to 742 Evergreen Ter"
                                in (orch_after_otp["response"])
                            )
                            expected_hold = (
                                f"Mail hold active from {expected_hold_start} "
                                f"through {expected_hold_end} (30 days"
                            )
                            assert expected_hold in orch_after_otp["response"]
                            assert "30.0 days" not in orch_after_otp["response"]

                            close_card = orch_after_otp["approval_card"]
                            assert close_card is not None
                            assert close_card["action"] == "close_account"
                            assert close_card["required_steps"] == ["consent", "otp", "staff"]
                            completed_step_types = {
                                s["type"] for s in close_card["completed_steps"]
                            }
                            assert "otp" in completed_step_types
                            assert "balance $5,200 is $1,000 or more" in close_card["reasons"]
                            assert "address changed today" in close_card["reasons"]
                            assert close_card["callback_required"] is True
                            close_appr_id = close_card["approval_id"]

                            consent2 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/consent",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={
                                        "approval_id": close_appr_id,
                                        "decision": "approve",
                                        "values_hash": close_card["values_hash"],
                                    },
                                )
                            ).json()
                            assert consent2["approval"]["status"] == "pending"

                            early_staff = await cp_client.post(
                                f"/queue/{close_appr_id}/decision",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={"decision": "approve"},
                            )
                            assert early_staff.status_code == 409
                            assert early_staff.json()["code"] == "callback_required_before_approve"
                            assert early_staff.json()["message"] == "Log the call-back first."

                            cb_resp = await cp_client.post(
                                f"/queue/{close_appr_id}/callback",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={
                                    "outcome": "reached",
                                    "notes": (
                                        "Verified move and $5,200 transfer to savings with John."
                                    ),
                                },
                            )
                            assert cb_resp.status_code == 200

                            staff_ok = await cp_client.post(
                                f"/queue/{close_appr_id}/decision",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={"decision": "approve"},
                            )
                            assert staff_ok.status_code == 200
                            assert staff_ok.json()["status"] == "approved"
                            assert "token" not in staff_ok.json()

                            updates_resp = (
                                await chan_client.get(
                                    f"/conversations/{conv_id}/updates",
                                    headers={HEADER_IDENTITY: john_tok},
                                )
                            ).json()
                            assert updates_resp["pending_approval_id"] is None
                            final_update = updates_resp["updates"][-1]["payload"]
                            assert final_update["status"] == "completed"
                            assert "Closed checking ending 1001" in final_update["response"]
                            assert (
                                "$5,200.00 transferred to savings ending 1002"
                                in final_update["response"]
                            )
                            assert "debit card ending 1001 cancelled" in final_update["response"]
                            assert "ACC-1001" not in final_update["response"]
                            assert "tok_deb_1001" not in final_update["response"]

                            close_key = str(load_agent_keys()["close_account"]["key"])
                            facts = (
                                await core_client.get(
                                    "/customers/CUST001/facts",
                                    headers={
                                        HEADER_AGENT_KEY: close_key,
                                        HEADER_IDENTITY: john_tok,
                                    },
                                )
                            ).json()
                            assert facts["balances"] == {"ACC-1002": "20200.00"}
                            acc_1001 = next(
                                a for a in facts["accounts"] if a["account_id"] == "ACC-1001"
                            )
                            assert acc_1001["status"] == "closed"
                            assert acc_1001["balance"] == "0.00"
                            deb_card = next(
                                c for c in facts["cards"] if c["card_id"] == "tok_deb_1001"
                            )
                            assert deb_card["status"] == "cancelled"
                            primary_addr = next(
                                a for a in facts["addresses"] if a["type"] == "primary"
                            )
                            mailing_addr = next(
                                a for a in facts["addresses"] if a["type"] == "mailing"
                            )
                            assert primary_addr["street"] == "742 Evergreen Ter"
                            assert mailing_addr["street"] == "PO Box 100"

                            all_notices = await rec_store.list_notices("CUST001")
                            mail_notices = [n for n in all_notices if n["channel"] == "mail"]
                            assert len(mail_notices) == 1
                            assert "456 Main St" in mail_notices[0]["destination"]

                            tl = (
                                await rec_client.get(
                                    f"/requests/{req_id}",
                                    headers={HEADER_IDENTITY: auditor_tok},
                                )
                            ).json()
                            ev_types = [e["type"] for e in tl["events"]]
                            for expected_ev in (
                                "request_started",
                                "plan_made",
                                "policy_decided",
                                "approval_requested",
                                "consent_given",
                                "otp_sent",
                                "otp_failed",
                                "blocked_attempt",
                                "staff_callback_logged",
                                "staff_decision",
                                "token_issued",
                                "receipt",
                                "notice_sent",
                            ):
                                assert expected_ev in ev_types, (
                                    f"Missing {expected_ev} in {ev_types}"
                                )

                            plan_ev = next(e for e in tl["events"] if e["type"] == "plan_made")
                            assert plan_ev["data"]["actions"] == [
                                "address_change",
                                "mail_hold",
                                "close_account",
                            ]
                            assert len(tl["agent_outbound"]) >= 6
                            assert len(tl["agent_inbound"]) >= 6
                            assert len(tl["model_calls"]) >= 1

                            verify_res = (await rec_client.get("/verify")).json()
                            assert verify_res["valid"] is True

            await chan_store.close()
            await cp_store.close()
        await core_store.close()
    await rec_store.close()
