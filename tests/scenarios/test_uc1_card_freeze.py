"""End-to-end HTTP scenario tests for Use Case 1: Card Freeze (Form & Chat paths, `ADR-012`)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.catalog import (
    review_catalog_agent,
    second_approve_catalog_agent,
    upload_vendor_card,
)
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from tests.conftest import wired_model_gateway
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_uc1_card_freeze_form_and_chat(backend_kind: str, tmp_path: Path) -> None:
    """Verify UC1 Form (0 model calls) and Chat (1 model call) through Egress to Card Vendor."""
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
    vendor_app, vendor_cards, vendor_calls = create_recorded_card_vendor_app(version="1.0.0")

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
                v1_card = build_python_signed_vendor_card("1")
                await upload_vendor_card(
                    cp_store, card=v1_card, staff_id="dana", request_id="req_upload_v1"
                )
                await review_catalog_agent(
                    cp_store,
                    name="card_services",
                    reviewer_id="dana",
                    decision="approve",
                    data_scopes={"freeze_card": ["card_token"]},
                    request_id="req_rev_v1",
                )
                await second_approve_catalog_agent(
                    cp_store,
                    name="card_services",
                    approver_id="coo",
                    decision="approve",
                    request_id="req_app_v1",
                )
                chan_store = ConversationStore(backend=chan_backend)
                await chan_store.initialize()
                egress_app = create_egress_app(
                    control_plane_client=cp_client,
                    records_client=rec_client,
                    core_client=core_client,
                    vendor_clients={"card_services": vendor_client},
                )
                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
                    ) as egress_client,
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
                            auditor_tok = issue_identity_token("auditor", "auditor")

                            # --- PART 1: UC1 Form Path (0 model calls) ---
                            conv1 = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]

                            form_res = (
                                await chan_client.post(
                                    f"/conversations/{conv1}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={
                                        "mode": "form",
                                        "skill": "freeze_card",
                                        "form_data": {"card_token": "credit card ending 4821"},
                                    },
                                )
                            ).json()
                            req_form_id = form_res["request_id"]
                            assert form_res["status"] == "completed"
                            assert (
                                "Credit card ending 4821 updated to frozen" in form_res["response"]
                            )
                            assert "tok_cc_4821" not in form_res["response"]
                            assert form_res["receipts"][0]["action"] == "freeze_card"
                            assert form_res["receipts"][0]["after"]["status"] == "frozen"

                            tl_form = (
                                await rec_client.get(
                                    f"/requests/{req_form_id}",
                                    headers={HEADER_IDENTITY: auditor_tok},
                                )
                            ).json()
                            assert len(tl_form["model_calls"]) == 0

                            form_outside = tl_form["outside_calls"]
                            assert len(form_outside) == 2
                            for oc in form_outside:
                                assert oc["destination"] == "vendor:card_services"
                                assert oc["field_names"] == ["card_token"]
                                assert oc["vendor_call_id"].startswith("vcall_")
                            assert [oc["vendor_call_id"] for oc in form_outside] == [
                                vc["vendor_call_id"] for vc in vendor_calls[:2]
                            ]
                            assert vendor_cards["tok_cc_4821"]["status"] == "frozen"

                            vendor_cards["tok_cc_4821"]["status"] = "active"

                            # --- PART 2: UC1 Chat Path (1 model call) ---
                            conv2 = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]

                            chat_res = (
                                await chan_client.post(
                                    f"/conversations/{conv2}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={
                                        "message": (
                                            "I lost my credit card ending 4821, please freeze it"
                                        ),
                                    },
                                )
                            ).json()
                            req_chat_id = chat_res["request_id"]
                            assert chat_res["status"] == "completed"
                            assert (
                                "Credit card ending 4821 updated to frozen" in chat_res["response"]
                            )
                            assert "tok_cc_4821" not in chat_res["response"]
                            assert chat_res["receipts"][0]["action"] == "freeze_card"
                            assert chat_res["receipts"][0]["after"]["status"] == "frozen"

                            tl_chat = (
                                await rec_client.get(
                                    f"/requests/{req_chat_id}",
                                    headers={HEADER_IDENTITY: auditor_tok},
                                )
                            ).json()
                            assert len(tl_chat["model_calls"]) == 1

                            chat_outside = tl_chat["outside_calls"]
                            assert len(chat_outside) == 2
                            for oc in chat_outside:
                                assert oc["destination"] == "vendor:card_services"
                                assert oc["field_names"] == ["card_token"]

                            verify_res = (await rec_client.get("/verify")).json()
                            assert verify_res["valid"] is True

                await chan_store.close()
                await cp_store.close()
            await core_store.close()
    await rec_store.close()
