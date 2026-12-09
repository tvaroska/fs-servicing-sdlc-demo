"""End-to-end HTTP scenario test for Trust Scene B: Vendor v2 Governance (`ADR-012`)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.approval import issue_approval_token
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_EGRESS_KEY,
    HEADER_IDENTITY,
    HEADER_SERVICE_KEY,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.keys import hash_key_material, load_egress_keys, load_service_keys
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from tests.conftest import a2a_send_rpc, wired_model_gateway, wired_phone_egress
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_scene_b_vendor_v2_catalog_lifecycle_and_suspension(
    backend_kind: str, tmp_path: Path
) -> None:
    """Verify Trust Scene B: v2 upload, broad-scope flag, send-back, narrow, approve, suspend."""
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
    cp_store = ControlPlaneStore(backend=cp_backend, otp_generator=lambda: "112233")
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)
    vendor_app, vendor_cards, vendor_calls = create_recorded_card_vendor_app(version="2.0.0")

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=vendor_app), base_url="http://card-vendor"
        ) as vendor_client,
    ):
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

                chan_store = ConversationStore(backend=chan_backend)
                await chan_store.initialize()

                async with (
                    wired_phone_egress(
                        cp_client=cp_client,
                        rec_client=rec_client,
                        core_client=core_client,
                        cp_store=cp_store,
                        vendor_clients={"card_services": vendor_client},
                    ) as (egress_client, _phone_client),
                    wired_model_gateway(rec_client=rec_client, cp_client=cp_client) as gw_client,
                ):
                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        egress_client=egress_client,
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
                            dana_tok = issue_identity_token("dana", "risk")
                            coo_tok = issue_identity_token("coo", "coo")
                            priya_tok = issue_identity_token("priya", "ops")
                            auditor_tok = issue_identity_token("auditor", "auditor")

                            # 1. Start with v1 uploaded and approved
                            v1_card = build_python_signed_vendor_card("1")
                            up_v1 = await cp_client.post(
                                "/catalog/vendor-cards",
                                headers={HEADER_IDENTITY: dana_tok},
                                json={"card": v1_card},
                            )
                            assert up_v1.status_code == 200
                            assert up_v1.json()["status"] == "pending"
                            v1_sha = up_v1.json()["card_sha"]

                            await cp_client.post(
                                "/catalog/card_services/review",
                                headers={HEADER_IDENTITY: dana_tok},
                                json={
                                    "card_sha": v1_sha,
                                    "decision": "approve",
                                    "data_scopes": {"freeze_card": ["card_token"]},
                                },
                            )
                            app_v1 = await cp_client.post(
                                "/catalog/card_services/second-approval",
                                headers={HEADER_IDENTITY: coo_tok},
                                json={"card_sha": v1_sha, "decision": "approve"},
                            )
                            assert app_v1.status_code == 200
                            assert app_v1.json()["status"] == "approved"

                            # 2. Upload v2 signed card (adds replace_card) -> goes back to pending
                            v2_card = build_python_signed_vendor_card("2")
                            up_v2 = await cp_client.post(
                                "/catalog/vendor-cards",
                                headers={HEADER_IDENTITY: dana_tok},
                                json={"card": v2_card},
                            )
                            assert up_v2.status_code == 200
                            assert up_v2.json()["status"] == "pending"
                            assert up_v2.json()["card"]["version"] == "2.0.0"
                            v2_sha = up_v2.json()["card_sha"]

                            # 3. Dana grants mailing_address across all skills (*) -> broad flag
                            rev_broad = await cp_client.post(
                                "/catalog/card_services/review",
                                headers={HEADER_IDENTITY: dana_tok},
                                json={
                                    "card_sha": v2_sha,
                                    "decision": "approve",
                                    "data_scopes": {"*": ["card_token", "mailing_address"]},
                                },
                            )
                            assert rev_broad.status_code == 200
                            rev_broad_body = rev_broad.json()
                            assert rev_broad_body["status"] == "reviewed"
                            assert rev_broad_body["broad_personal_data"] is True

                            # 4. COO attempts to send back without reason -> refused with 400
                            sb_no_reason = await cp_client.post(
                                "/catalog/card_services/second-approval",
                                headers={HEADER_IDENTITY: coo_tok},
                                json={"card_sha": v2_sha, "decision": "send_back", "reason": ""},
                            )
                            assert sb_no_reason.status_code == 400

                            # 5. COO sends back with explicit reason -> returns to pending
                            sb_ok = await cp_client.post(
                                "/catalog/card_services/second-approval",
                                headers={HEADER_IDENTITY: coo_tok},
                                json={
                                    "card_sha": v2_sha,
                                    "decision": "send_back",
                                    "reason": "mailing_address must be scoped to replace_card only",
                                },
                            )
                            assert sb_ok.status_code == 200
                            assert sb_ok.json()["status"] == "pending"
                            assert (
                                sb_ok.json()["send_back_reason"]
                                == "mailing_address must be scoped to replace_card only"
                            )

                            # 6. Dana narrows scopes per skill -> broad_personal_data is False
                            rev_narrow = await cp_client.post(
                                "/catalog/card_services/review",
                                headers={HEADER_IDENTITY: dana_tok},
                                json={
                                    "card_sha": v2_sha,
                                    "decision": "approve",
                                    "data_scopes": {
                                        "freeze_card": ["card_token"],
                                        "replace_card": ["card_token", "mailing_address"],
                                    },
                                },
                            )
                            assert rev_narrow.status_code == 200
                            assert rev_narrow.json()["status"] == "reviewed"
                            assert rev_narrow.json()["broad_personal_data"] is False

                            # 7. COO approves v2 -> status becomes approved
                            app_v2 = await cp_client.post(
                                "/catalog/card_services/second-approval",
                                headers={HEADER_IDENTITY: coo_tok},
                                json={"card_sha": v2_sha, "decision": "approve"},
                            )
                            assert app_v2.status_code == 200
                            assert app_v2.json()["status"] == "approved"

                            # 7b. Start a mid-session replace_card while approved (prepare runs)
                            conv_mid = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]
                            rep_prep = (
                                await chan_client.post(
                                    f"/conversations/{conv_mid}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={
                                        "mode": "form",
                                        "skill": "replace_card",
                                    "form_data": {
                                        "card_token": "credit card ending 4821",
                                        "mailing_address": (
                                            "742 Evergreen Ter, Springfield, IL 62704"
                                        ),
                                    },
                                    },
                                )
                            ).json()
                            assert rep_prep["status"] == "input_required"
                            mid_appr_id = rep_prep["approval_card"]["approval_id"]
                            mid_req_id = rep_prep["request_id"]
                            assert len(vendor_calls) == 1
                            assert vendor_calls[0]["mode"] == "prepare"

                            await chan_client.post(
                                f"/conversations/{conv_mid}/consent",
                                headers={HEADER_IDENTITY: john_tok},
                                json={
                                    "approval_id": mid_appr_id,
                                    "decision": "approve",
                                    "values_hash": rep_prep["approval_card"]["values_hash"],
                                },
                            )

                            # 8. Dana suspends card_services mid-session -> key hashes published
                            susp = await cp_client.post(
                                "/catalog/card_services/suspend",
                                headers={HEADER_IDENTITY: dana_tok},
                                json={"reason": "Vendor anomaly detected during monitoring"},
                            )
                            assert susp.status_code == 200
                            assert susp.json()["status"] == "suspended"

                            revoked = (
                                await cp_client.get(
                                    "/catalog/revoked-keys",
                                    headers={HEADER_SERVICE_KEY: load_service_keys()["core"]},
                                )
                            ).json()
                            assert (
                                hash_key_material("vendor:card_services")
                                in revoked["revoked_key_hashes"]
                            )

                            # 8b. Completing OTP on the in-flight session fails closed at execute
                            otp_mid = (
                                await chan_client.post(
                                    f"/conversations/{conv_mid}/otp",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={"approval_id": mid_appr_id, "code": "112233"},
                                )
                            ).json()
                            assert otp_mid["verified"] is True
                            assert otp_mid["orchestrator"]["status"] == "stopped"
                            assert otp_mid["orchestrator"]["handoff"]["tag"] == "vendor_unavailable"
                            tl_mid = (
                                await rec_client.get(
                                    f"/requests/{mid_req_id}",
                                    headers={HEADER_IDENTITY: auditor_tok},
                                )
                            ).json()
                            assert any(e["type"] == "blocked_attempt" for e in tl_mid["events"])
                            assert len(vendor_calls) == 1
                            assert vendor_cards["tok_cc_4821"]["status"] == "active"

                            # 8c. Direct Egress call for suspended vendor also fails closed (403)
                            rep_vals = {
                                "card_token": "tok_cc_4821",
                                "mailing_address": "742 Evergreen Ter, Springfield, IL 62704",
                            }
                            direct_appr = issue_approval_token(
                                aud="card_services",
                                sub="CUST001",
                                act="replace_card",
                                values=rep_vals,
                                steps=[
                                    {"type": "consent", "at": "2026-03-15T12:00:00Z"},
                                    {"type": "otp", "at": "2026-03-15T12:00:01Z"},
                                ],
                                policy_hash=cp_store.policy.policy_hash,
                                request_id="req_mid_direct_egress",
                            )
                            direct_egress = await egress_client.post(
                                "/vendor/card_services/a2a",
                                headers={
                                    HEADER_EGRESS_KEY: load_egress_keys()["orchestrator"],
                                    HEADER_IDENTITY: john_tok,
                                },
                                json=a2a_send_rpc(
                                    {
                                        "mode": "execute",
                                        "skill": "replace_card",
                                        "values": rep_vals,
                                    },
                                    metadata={
                                        META_IDENTITY: john_tok,
                                        META_APPROVAL: direct_appr,
                                        META_REQUEST_ID: "req_mid_direct_egress",
                                        META_CONVERSATION_ID: conv_mid,
                                    },
                                ),
                            )
                            assert direct_egress.status_code == 403
                            assert direct_egress.json()["code"] == "vendor_suspended"
                            assert len(vendor_calls) == 1

                            # 9. John tries to freeze his card while suspended -> handoff in queue
                            conv_id = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]

                            freeze_res = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={
                                        "mode": "form",
                                        "skill": "freeze_card",
                                        "form_data": {"card_token": "credit card ending 4821"},
                                    },
                                )
                            ).json()
                            req_susp_id = freeze_res["request_id"]
                            assert "temporarily unavailable" in freeze_res["response"]

                            q_data = (
                                await cp_client.get("/queue", headers={HEADER_IDENTITY: priya_tok})
                            ).json()
                            handoffs = q_data["handoffs"]
                            assert any(
                                h["tag"] == "vendor_unavailable" and h["request_id"] == req_susp_id
                                for h in handoffs
                            )

                            tl = (
                                await rec_client.get(
                                    f"/requests/{req_susp_id}",
                                    headers={HEADER_IDENTITY: auditor_tok},
                                )
                            ).json()
                            ev_types = [e["type"] for e in tl["events"]]
                            assert "blocked_attempt" in ev_types
                            assert "handoff_opened" in ev_types

                            verify_res = (await rec_client.get("/verify")).json()
                            assert verify_res["valid"] is True

            await chan_store.close()
            await cp_store.close()
        await core_store.close()
    await rec_store.close()
