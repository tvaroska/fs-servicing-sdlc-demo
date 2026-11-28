"""Unit tests for `bank.egress` (`:8030`): allowlist matrix, scope filter, ID rewrite, USPS."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from a2a.types import AgentSkill
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    HEADER_VENDOR_CALL_ID,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
    META_VENDOR_CALL_ID,
)
from bank.common.keys import load_egress_keys, load_private_key_pem, load_service_keys
from bank.common.servicing import (
    SkillExtensionSpec,
    agent_card_to_dict,
    build_servicing_agent_card,
    sign_agent_card,
)
from bank.common.store import InMemoryBackend
from bank.control_plane.catalog import (
    review_catalog_agent,
    second_approve_catalog_agent,
    suspend_catalog_agent,
    upload_vendor_card,
)
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore


def _build_signed_vendor_card() -> dict[str, Any]:
    card = build_servicing_agent_card(
        name="card_services",
        description="External Card Processor",
        url="http://card-vendor:8401",
        version="2.0.0",
        display_name="Card Services Vendor",
        owner="External Card Processor Inc.",
        risk_tier="low",
        skills=[
            AgentSkill(
                id="freeze_card",
                name="Freeze Card",
                description="Freeze card",
                tags=["card"],
            ),
            AgentSkill(
                id="replace_card",
                name="Replace Card",
                description="Replace card",
                tags=["card"],
            ),
        ],
        skill_specs={
            "freeze_card": SkillExtensionSpec(
                input_schema={"type": "object"},
                data_scope=["card_token"],
            ),
            "replace_card": SkillExtensionSpec(
                input_schema={"type": "object"},
                data_scope=["card_token", "mailing_address"],
            ),
        },
    )
    signed = sign_agent_card(card, load_private_key_pem("card_vendor"))
    return agent_card_to_dict(signed)


def _make_a2a_rpc(skill: str, values: dict[str, Any], identity_token: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "rpc_1",
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": "m_1",
                "role": "ROLE_USER",
                "parts": [
                    {
                        "data": {
                            "mode": "prepare",
                            "skill": skill,
                            "values": values,
                        }
                    }
                ],
            },
            "metadata": {
                META_IDENTITY: identity_token,
                META_APPROVAL: "eyJ_secret_approval_jwt",
                META_REQUEST_ID: "req_egress_test",
                META_CONVERSATION_ID: "conv_egress_test",
            },
        },
    }


@pytest.mark.asyncio
async def test_egress_allowlist_matrix_and_usps_proxy(tmp_path: Path) -> None:
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            cp_store.records_client = rec_client
            await cp_store.initialize()
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                app = create_egress_app(
                    control_plane_client=cp_client,
                    records_client=rec_client,
                    core_client=core_client,
                )
                egress_keys = load_egress_keys()
                john_tok = issue_identity_token("CUST001", "customer")

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://egress"
                ) as client:
                    r_missing = await client.get(
                        "/usps/address?streetAddress=742+Evergreen+Ter&ZIPCode=62704"
                    )
                    assert r_missing.status_code == 403
                    assert r_missing.json()["code"] == "missing_egress_key"

                    r_wrong_dest = await client.get(
                        "/usps/address?streetAddress=742+Evergreen+Ter&ZIPCode=62704",
                        headers={HEADER_EGRESS_KEY: egress_keys["orchestrator"]},
                    )
                    assert r_wrong_dest.status_code == 403
                    assert r_wrong_dest.json()["code"] == "destination_not_allowed"

                    r_wrong_vendor = await client.post(
                        "/vendor/card_services/a2a",
                        json=_make_a2a_rpc("freeze_card", {"card_token": "tok_cc_4821"}, john_tok),
                        headers={HEADER_EGRESS_KEY: egress_keys["address_change"]},
                    )
                    assert r_wrong_vendor.status_code == 403
                    assert r_wrong_vendor.json()["code"] == "destination_not_allowed"

                    r_street_only = await client.get(
                        "/usps/address?streetAddress=742+Evergreen+Ter",
                        headers={HEADER_EGRESS_KEY: egress_keys["address_change"]},
                    )
                    assert r_street_only.status_code == 403
                    assert r_street_only.json()["code"] == "invalid_usps_params"

                    r_usps_ok = await client.get(
                        "/usps/address?streetAddress=742+Evrgreen+Ter&city=Springfeld&state=IL&ZIPCode=62704",
                        headers={
                            HEADER_EGRESS_KEY: egress_keys["address_change"],
                            HEADER_REQUEST_ID: "req_usps_ok",
                            HEADER_CONVERSATION_ID: "conv_usps_ok",
                        },
                    )
                    assert r_usps_ok.status_code == 200
                    assert r_usps_ok.json()["address"]["streetAddress"] == "742 Evergreen Ter"

                    outside_rows = await rec_store.backend.select_rows(
                        "outside_calls", where={"request_id": "req_usps_ok"}
                    )
                    assert len(outside_rows) == 1
                    assert outside_rows[0]["source_agent"] == "address_change"
                    assert outside_rows[0]["destination"] == "usps:address"
                    assert outside_rows[0]["field_names"] == [
                        "ZIPCode",
                        "city",
                        "state",
                        "streetAddress",
                    ]

            await core_store.close()
        await cp_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_egress_vendor_scope_filtering_id_rewriting_and_suspension(tmp_path: Path) -> None:
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    received_by_vendor: list[dict[str, Any]] = []
    vendor_app = FastAPI()

    @vendor_app.post("/")
    async def _vendor_endpoint(request: Request) -> JSONResponse:
        body = await request.json()
        received_by_vendor.append(
            {
                "headers": dict(request.headers),
                "body": body,
            }
        )
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": body.get("id", "1"),
                "result": {
                    "task": {
                        "id": "task_vendor_1",
                        "contextId": "ctx_vendor_1",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [
                            {
                                "artifactId": "art_v1",
                                "name": "service_result",
                                "parts": [
                                    {
                                        "data": {
                                            "status": "ready",
                                            "values": {"card_token": "tok_cc_4821"},
                                        }
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            cp_store.records_client = rec_client
            await cp_store.initialize()
            await upload_vendor_card(cp_store, card=_build_signed_vendor_card(), staff_id="dana")
            await review_catalog_agent(
                cp_store,
                name="card_services",
                reviewer_id="dana",
                decision="approve",
                data_scopes={
                    "freeze_card": ["card_token"],
                    "replace_card": ["card_token", "mailing_address"],
                },
            )
            await second_approve_catalog_agent(
                cp_store,
                name="card_services",
                approver_id="coo",
                decision="approve",
            )
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            egress_keys = load_egress_keys()
            expected_vendor_cred = (
                egress_keys.get("card_vendor_credential")
                or load_service_keys()["card_vendor_credential"]
            )
            john_tok = issue_identity_token("CUST001", "customer")

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://core"
                ) as core_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=vendor_app), base_url="http://card-vendor"
                ) as vendor_client,
            ):
                egress_app = create_egress_app(
                    control_plane_client=cp_client,
                    records_client=rec_client,
                    core_client=core_client,
                    vendor_clients={"card_services": vendor_client},
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
                ) as client:
                    r_ok = await client.post(
                        "/vendor/card_services/a2a",
                        json=_make_a2a_rpc("freeze_card", {"card_token": "tok_cc_4821"}, john_tok),
                        headers={
                            HEADER_EGRESS_KEY: egress_keys["orchestrator"],
                            HEADER_IDENTITY: john_tok,
                            HEADER_REQUEST_ID: "req_egress_ok",
                            HEADER_CONVERSATION_ID: "conv_egress_ok",
                        },
                    )
                    assert r_ok.status_code == 200
                    assert len(received_by_vendor) == 1
                    seen = received_by_vendor[0]

                    assert seen["headers"]["authorization"] == f"Bearer {expected_vendor_cred}"
                    vcall_id = seen["headers"][HEADER_VENDOR_CALL_ID]
                    assert vcall_id.startswith("vcall_")
                    seen_meta = seen["body"]["params"]["metadata"]
                    assert seen_meta == {META_VENDOR_CALL_ID: vcall_id}
                    assert META_IDENTITY not in seen_meta
                    assert META_APPROVAL not in seen_meta
                    assert META_REQUEST_ID not in seen_meta

                    outside = await rec_store.backend.select_rows(
                        "outside_calls", where={"request_id": "req_egress_ok"}
                    )
                    assert len(outside) == 1
                    assert outside[0]["field_names"] == ["card_token"]
                    assert outside[0]["vendor_call_id"] == vcall_id
                    assert "tok_cc_4821" not in str(outside[0])

                    r_over = await client.post(
                        "/vendor/card_services/a2a",
                        json=_make_a2a_rpc(
                            "freeze_card",
                            {
                                "card_token": "tok_cc_4821",
                                "mailing_address": "742 Evergreen Ter",
                            },
                            john_tok,
                        ),
                        headers={
                            HEADER_EGRESS_KEY: egress_keys["orchestrator"],
                            HEADER_IDENTITY: john_tok,
                            HEADER_REQUEST_ID: "req_egress_over",
                        },
                    )
                    assert r_over.status_code == 403
                    assert r_over.json()["code"] == "data_scope_exceeded"
                    assert r_over.json()["over_shared_fields"] == ["mailing_address"]
                    assert len(received_by_vendor) == 1

                    over_events = await rec_store.backend.select_rows(
                        "events", where={"request_id": "req_egress_over"}
                    )
                    assert any(
                        e["type"] == "blocked_attempt"
                        and e["data"]["code"] == "data_scope_exceeded"
                        for e in over_events
                    )

                    await suspend_catalog_agent(cp_store, name="card_services", staff_id="dana")
                    r_susp = await client.post(
                        "/vendor/card_services/a2a",
                        json=_make_a2a_rpc("freeze_card", {"card_token": "tok_cc_4821"}, john_tok),
                        headers={
                            HEADER_EGRESS_KEY: egress_keys["orchestrator"],
                            HEADER_IDENTITY: john_tok,
                            HEADER_REQUEST_ID: "req_egress_susp",
                        },
                    )
                    assert r_susp.status_code == 403
                    assert r_susp.json()["code"] == "vendor_suspended"
                    assert len(received_by_vendor) == 1

                    # S-6: Unauthenticated egress call ignores caller-supplied x-fs-request-id
                    r_unauth = await client.get(
                        "/usps/address?streetAddress=742+Evergreen+Ter&ZIPCode=62704",
                        headers={
                            HEADER_REQUEST_ID: "req_forged_egress",
                            HEADER_CONVERSATION_ID: "conv_forged_egress",
                        },
                    )
                    assert r_unauth.status_code == 403
                    forged_evs = await rec_store.backend.select_rows(
                        "events", where={"request_id": "req_forged_egress"}
                    )
                    assert forged_evs == []
                    unauth_evs = await rec_store.backend.select_rows(
                        "events", where={"request_id": "req_egress_unauth"}
                    )
                    assert any(e["type"] == "blocked_attempt" for e in unauth_evs)

            await core_store.close()
        await cp_store.close()
    await rec_store.close()
