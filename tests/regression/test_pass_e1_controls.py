"""Failing-first HTTP control tests for Pass E1 (`httpx.ASGITransport` path).

Every test in this module was written against `44e0a8d` to fail over the HTTP
path before implementing the corresponding Pass E1 fix:
- `test_e1_1_*`    : Step 1 (single typed HTTP transport in `bank/common/clients/`)
- `test_e1_2a_*`   : Step 2.a (policy fail-closed, catalog refuses unmapped skills, `replace_card`)
- `test_e1_2b_*`   : Step 2.b (control-plane auth, OTP ownership/HMAC/redaction, channel allowlist)
- `test_e1_2c_*`   : Step 2.c (core hashes executed params, fixed `allowed_steps`, no free money)
- `test_e1_2d_*`   : Step 2.d (form path approved-only + re-check before `execute`)
- `test_e1_2e_*`   : Step 2.e (policy facts fetched from Core; missing facts stop)
- `test_e1_2f_*`   : Step 2.f (revocation fails closed; `/catalog/revoked-keys` hashes only)
- `test_e1_2g_*`   : Step 2.g (egress verifies card ownership & builds body from scratch)
- `test_e1_2h_*`   : Step 2.h (sanctions screens Core name, stops on missing files, neutral msg)
- `test_e1_2i_*`   : Step 2.i (`register_agents` & `auditor_check` independent of `web_identity`)
- `test_e1_3abc_*` : Step 3.a-c (auditor catches missing `token_issued` & missing sources)
- `test_e1_3def_*` : Step 3.d-f (records caller binding, all-table signing, anchors, HMAC, prompts)
- `test_e1_4_*`    : Step 4 (no demo fallback plans, keyword routing, or customer fault flags)
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import sqlite3
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.approval import issue_approval_token
from bank.common.canonical import hmac_customer_id
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    HEADER_SERVICE_KEY,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.keys import (
    MissingKeyMaterialError,
    load_agent_keys,
    load_egress_keys,
    load_model_keys,
    load_service_keys,
    write_all_keys,
)
from bank.common.servicing import (
    SkillExtensionSpec,
    agent_card_to_dict,
    build_servicing_agent_card,
)
from bank.common.store import InMemoryBackend, SqlBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.dispatch import SpecialistDispatcher
from bank.orchestrator.server import create_orchestrator_app
from bank.orchestrator.toolset import ServicingToolset
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from model_gateway.custom_auth import RevokedKeyCache, verify_model_caller_key
from model_gateway.litellm_provider import get_litellm_proxy_app
from scripts.auditor_check import _run_against_db_dir, _run_against_http
from scripts.register_agents import (
    apply_baseline_to_store,
    build_specialist_card_dicts,
    register_all_via_http,
)
from specialists.address_change.server import create_address_change_app
from specialists.close_account.server import create_close_account_app
from specialists.mail_hold.server import create_mail_hold_app
from specialists.open_account.server import create_open_account_app
from tests.conftest import (
    A2A_HEADERS,
    extract_result,
    make_sync_cp_client,
    wired_model_gateway,
    wired_phone_egress,
)
from tests.regression._probe_reference import (
    ScriptedLlm,
    call_tool_step,
    customer_headers,
    say_step,
)


def _staff_headers(staff_id: str, role: str) -> dict[str, str]:
    tok = issue_identity_token(sub=staff_id, role=role)  # type: ignore[arg-type]
    return {HEADER_IDENTITY: tok}


def _svc_headers(service_name: str = "orchestrator") -> dict[str, str]:
    keys = load_service_keys()
    key = keys.get(service_name) or keys["orchestrator"]
    return {HEADER_SERVICE_KEY: key}


async def _seed_approved_specialists_over_http(
    cp_store: ControlPlaneStore,
    cp_client: httpx.AsyncClient,
) -> None:
    """Apply deployer-signed baseline and verify specialist registration over HTTP."""
    del cp_store
    rows = await register_all_via_http(
        "http://control-plane",
        apply_baseline=True,
        image_digest="sha256:pass_e1",
        client=cp_client,
    )
    assert len(rows) == 4


# ---------------------------------------------------------------------------
# Step 1: One transport (`bank/common/clients/`, zero direct-store branches)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_1_one_transport_no_direct_store_or_url_branches_in_callers(
    tmp_path: Path,
) -> None:
    """Step 1: Callers expose zero `*_store` bypass params and use `bank/common/clients`."""
    assert importlib.util.find_spec("bank.common.clients") is not None, (
        "Missing shared typed HTTP client package bank/common/clients"
    )
    clients_mod = importlib.import_module("bank.common.clients")
    for cls_name in ("ControlPlaneClient", "RecordsClient", "CoreClient", "EgressClient"):
        assert hasattr(clients_mod, cls_name), f"Missing {cls_name} in bank.common.clients"

    forbidden_store_params = {"records_store", "control_plane_store", "core_store"}
    targets: list[tuple[str, Any]] = [
        ("create_orchestrator_app", create_orchestrator_app),
        ("create_channel_app", create_channel_app),
        ("create_egress_app", create_egress_app),
        ("ControlPlaneStore.__init__", ControlPlaneStore.__init__),
        ("CoreStore.__init__", CoreStore.__init__),
        ("ServicingToolset.__init__", ServicingToolset.__init__),
        ("SpecialistDispatcher.__init__", SpecialistDispatcher.__init__),
        ("RevokedKeyCache.__init__", RevokedKeyCache.__init__),
        ("verify_model_caller_key", verify_model_caller_key),
    ]
    leaked: list[str] = []
    for label, fn in targets:
        params = set(inspect.signature(fn).parameters.keys())
        overlap = sorted(params & forbidden_store_params)
        if overlap:
            leaked.append(f"{label}: {overlap}")
    assert not leaked, f"Direct-store bypass parameters remain on callers: {leaked}"


# ---------------------------------------------------------------------------
# Step 2.a: Policy fail-closed, catalog refuses unmapped skill, `replace_card`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2a_policy_non_2xx_and_unmapped_action_stop_and_catalog_refuses_unmapped_skill(
    tmp_path: Path,
) -> None:
    """Step 2.a: Non-2xx `/policy/decide` and unmapped skills stop; `replace_card` requires OTP."""
    from a2a.types import AgentSkill

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        cp_app = create_control_plane_app(store=cp_store)

        core_store = CoreStore(
            backend=InMemoryBackend(CORE_METADATA),
            records_client=rec_client,
        )
        await core_store.initialize(seed=True)
        core_app = create_core_app(store=core_store)

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
            ) as cp_client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client,
        ):
            core_store.control_plane_client = cp_client
            # 1. `replace_card` in policy.yaml requires consent + otp
            rc_resp = await cp_client.post(
                "/policy/decide",
                json={"action": "replace_card", "facts": {}},
                headers=_svc_headers("orchestrator"),
            )
            assert rc_resp.status_code == 200, rc_resp.text
            rc_body = rc_resp.json()
            assert rc_body["stopped"] is False
            assert rc_body["required_steps"] == ["consent", "otp"]

            # 2. Action with no policy entry stops
            unmapped_resp = await cp_client.post(
                "/policy/decide",
                json={"action": "wire_international", "facts": {}},
                headers=_svc_headers("orchestrator"),
            )
            assert unmapped_resp.status_code == 200, unmapped_resp.text
            assert unmapped_resp.json()["stopped"] is True

            # 3. Catalog refuses registering a skill with no policy entry
            unmapped_card = agent_card_to_dict(
                build_servicing_agent_card(
                    name="rogue_wire_agent",
                    description="International wire agent",
                    url="http://localhost:8299",
                    version="1.0.0",
                    display_name="Wire Agent",
                    owner="Test",
                    risk_tier="high",
                    skills=[
                        AgentSkill(
                            id="wire_international",
                            name="Wire International",
                            description="Send wire",
                            tags=["wire"],
                        )
                    ],
                    skill_specs={
                        "wire_international": SkillExtensionSpec(
                            input_schema={"type": "object", "properties": {}},
                            data_scope=[],
                        )
                    },
                )
            )
            reg_unmapped = await cp_client.post(
                "/catalog/register",
                json={"card": unmapped_card, "image_digest": "sha256:wire:v1"},
                headers=_svc_headers("registrar"),
            )
            assert reg_unmapped.status_code == 400

            # 4. Non-2xx from /policy/decide stops execution before Core mutation
            await _seed_approved_specialists_over_http(cp_store, cp_client)
            broken_cp = FastAPI()

            @broken_cp.get("/catalog/approved")
            @broken_cp.get("/catalog")
            async def _proxy_cat(request: Request) -> JSONResponse:
                r = await cp_client.get(request.url.path, headers=_svc_headers("orchestrator"))
                return JSONResponse(status_code=r.status_code, content=r.json())

            @broken_cp.post("/policy/decide")
            async def _broken_decide() -> JSONResponse:
                return JSONResponse(status_code=500, content={"detail": "policy engine down"})

            @broken_cp.post("/handoffs")
            async def _proxy_handoff(request: Request) -> JSONResponse:
                r = await cp_client.post(
                    "/handoffs",
                    content=await request.body(),
                    headers={
                        **_svc_headers("orchestrator"),
                        "content-type": "application/json",
                    },
                )
                return JSONResponse(status_code=r.status_code, content=r.json())

            mh_app = create_mail_hold_app(core_client=core_client, records_client=rec_client)
            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=broken_cp),
                    base_url="http://broken-cp",
                ) as broken_cp_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=mh_app),
                    base_url="http://mail-hold",
                ) as mh_client,
            ):
                orch_app = create_orchestrator_app(
                    control_plane_client=broken_cp_client,
                    core_client=core_client,
                    records_client=rec_client,
                    specialist_clients={"mail_hold": mh_client},
                    llm=ScriptedLlm([say_step("unused")]),
                )
                conv_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
                await conv_store.initialize()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=orch_app),
                    base_url="http://orchestrator",
                ) as orch_client:
                    chan_app = create_channel_app(
                        store=conv_store,
                        orchestrator_http_client=orch_client,
                        control_plane_client=cp_client,
                        records_client=rec_client,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=chan_app),
                        base_url="http://channel",
                    ) as chan_client:
                        hdrs = customer_headers("CUST001")
                        conv_id = (await chan_client.post("/conversations", headers=hdrs)).json()[
                            "conversation_id"
                        ]
                        form_resp = await chan_client.post(
                            f"/conversations/{conv_id}/messages",
                            headers=hdrs,
                            json={
                                "mode": "form",
                                "skill": "mail_holds_404" if False else "mail_hold",
                                "form_data": {
                                    "start_date": "2026-06-01",
                                    "end_date": "2026-06-10",
                                },
                            },
                        )
                        assert form_resp.json()["status"] != "completed"
                        holds = await core_store.backend.select_rows("mail_holds")
                        assert holds == [], (
                            "Mail hold executed despite HTTP 500 from /policy/decide"
                        )


# ---------------------------------------------------------------------------
# Step 2.b (part 1): Control-plane auth, OTP ownership, HMAC, staff redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2b_control_plane_auth_otp_ownership_hmac_and_redaction(
    tmp_path: Path,
) -> None:
    """Step 2.b: CP routes require auth; OTP checks ownership, stores HMAC, hides tokens/codes."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        core_store = CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=rec_client)
        await core_store.initialize(seed=True)
        core_app = create_core_app(store=core_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app), base_url="http://core"
        ) as core_client:
            cp_kwargs: dict[str, Any] = {
                "backend": InMemoryBackend(CONTROL_PLANE_METADATA),
                "records_client": rec_client,
            }
            sig_params = inspect.signature(ControlPlaneStore.__init__).parameters
            if "core_client" in sig_params:
                cp_kwargs["core_client"] = core_client
            if "otp_generator" in sig_params:
                cp_kwargs["otp_generator"] = lambda: "654321"

            cp_store = ControlPlaneStore(**cp_kwargs)
            await cp_store.initialize()
            cp_app = create_control_plane_app(store=cp_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
                ) as cp_client,
                wired_phone_egress(
                    cp_client=cp_client,
                    rec_client=rec_client,
                    core_client=core_client,
                    cp_store=cp_store,
                ) as (_, _),
            ):
                core_store.control_plane_client = cp_client
                # 1. Every non-health route rejects unauthenticated callers
                unauth_calls = [
                    ("GET", "/catalog", None),
                    ("GET", "/catalog/approved", None),
                    ("GET", "/catalog/revoked-keys", None),
                    ("POST", "/catalog/register", {"card": {}, "image_digest": "sha256:x"}),
                    ("POST", "/policy/decide", {"action": "mail_hold", "facts": {}}),
                    (
                        "POST",
                        "/approvals",
                        {
                            "request_id": "req_1",
                            "conversation_id": "conv_1",
                            "customer_id": "CUST001",
                            "specialist": "address_change",
                            "action": "address_change",
                            "values": {"street": "742 Evergreen Ter"},
                        },
                    ),
                    ("GET", "/approvals/appr_missing", None),
                    ("POST", "/approvals/appr_missing/otp/send", {}),
                    ("POST", "/approvals/appr_missing/otp/verify", {"code": "123456"}),
                    (
                        "POST",
                        "/handoffs",
                        {
                            "request_id": "req_1",
                            "customer_id": "CUST001",
                            "tag": "handoff",
                            "summary": "help",
                        },
                    ),
                ]
                for method, path, payload in unauth_calls:
                    resp = await cp_client.request(method, path, json=payload)
                    assert resp.status_code in {401, 403}, (
                        f"Unauthenticated {method} {path} returned {resp.status_code}"
                    )

                # 2. Create approval with service key; send OTP attempting fixed_code="999999"
                create_resp = await cp_client.post(
                    "/approvals",
                    headers=_svc_headers("orchestrator"),
                    json={
                        "request_id": "req_otp_e1",
                        "conversation_id": "conv_otp_e1",
                        "customer_id": "CUST001",
                        "specialist": "address_change",
                        "action": "address_change",
                        "values": {
                            "street": "742 Evergreen Ter",
                            "city": "Springfield",
                            "state": "IL",
                            "zip_code": "62704",
                            "replace_mailing": False,
                        },
                    },
                )
                assert create_resp.status_code == 200, create_resp.text
                approval_id = create_resp.json()["approval_id"]

                send_resp = await cp_client.post(
                    f"/approvals/{approval_id}/otp/send",
                    headers=_svc_headers("orchestrator"),
                    json={"fixed_code": "999999"},
                )
                assert send_resp.status_code in {200, 422}, send_resp.text
                if send_resp.status_code == 200:
                    send_body = send_resp.json()
                    assert "demo_code" not in send_body
                    assert "otp_code" not in send_body

                stored_row = await cp_store.backend.select_one(
                    "approvals", where={"approval_id": approval_id}
                )
                assert stored_row is not None
                assert stored_row.get("otp_code") is None, "Plaintext otp_code stored in DB"
                assert stored_row.get("otp_hmac"), "Missing HMAC digest for OTP code"
                assert len(str(stored_row["otp_hmac"])) == 64

                # 3. Wrong customer (CUST002) cannot verify CUST001's OTP
                wrong_cust = await cp_client.post(
                    f"/approvals/{approval_id}/otp/verify",
                    headers=customer_headers("CUST002"),
                    json={"code": "654321"},
                )
                assert wrong_cust.status_code == 403

                # 4. Complete consent + OTP as CUST001; staff/customer never receive raw token
                c_resp = await cp_client.post(
                    f"/approvals/{approval_id}/consent",
                    headers=customer_headers("CUST001"),
                )
                assert c_resp.status_code == 200
                assert "token" not in c_resp.json()

                v_resp = await cp_client.post(
                    f"/approvals/{approval_id}/otp/verify",
                    headers=customer_headers("CUST001"),
                    json={"code": "654321"},
                )
                assert v_resp.status_code == 200, v_resp.text
                assert v_resp.json()["verified"] is True
                assert "token" not in v_resp.json()

                staff_get = await cp_client.get(
                    f"/approvals/{approval_id}",
                    headers=_staff_headers("priya", "ops"),
                )
                assert staff_get.status_code in {200, 403}
                if staff_get.status_code == 200:
                    assert "token" not in staff_get.json()

                queue_get = await cp_client.get("/queue", headers=_staff_headers("priya", "ops"))
                assert queue_get.status_code == 200
                assert "eyJ" not in queue_get.text


# ---------------------------------------------------------------------------
# Step 2.b (part 2): Channel proxy per-role path allowlist
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2b_channel_proxy_per_role_path_allowlist(tmp_path: Path) -> None:
    """Step 2.b: Channel proxy restricts `/proxy/control-plane/*` and `/proxy/records/*`."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        cp_app = create_control_plane_app(store=cp_store)

        conv_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
        await conv_store.initialize()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client:
            chan_app = create_channel_app(
                store=conv_store,
                control_plane_client=cp_client,
                records_client=rec_client,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=chan_app), base_url="http://channel"
            ) as chan_client:
                forbidden_cases = [
                    ("GET", "/proxy/control-plane/catalog", _staff_headers("priya", "ops")),
                    ("GET", "/proxy/records/audit-export", _staff_headers("priya", "ops")),
                    (
                        "POST",
                        "/proxy/control-plane/queue/appr_1/decision",
                        _staff_headers("dana", "risk"),
                    ),
                    (
                        "POST",
                        "/proxy/records/retention/purge",
                        _staff_headers("coo", "coo"),
                    ),
                    ("GET", "/proxy/control-plane/queue", _staff_headers("auditor", "auditor")),
                    ("POST", "/proxy/records/anchor", _staff_headers("auditor", "auditor")),
                    (
                        "GET",
                        "/proxy/control-plane/approvals/appr_1",
                        _staff_headers("dana", "risk"),
                    ),
                    (
                        "POST",
                        "/proxy/control-plane/policy/decide",
                        _staff_headers("dana", "risk"),
                    ),
                ]
                for method, path, headers in forbidden_cases:
                    resp = await chan_client.request(
                        method, path, headers=headers, json={} if method == "POST" else None
                    )
                    assert resp.status_code == 403, (
                        f"Expected 403 for {method} {path}, got {resp.status_code}: {resp.text}"
                    )


# ---------------------------------------------------------------------------
# Step 2.c: Core parameter hashing, no `already_funded` bypass, allowed_steps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2c_core_hashes_executed_params_enforces_allowed_steps_and_atomic_tx(
    tmp_path: Path,
) -> None:
    """Step 2.c: Core hashes executed fields, fixes allowed steps, and checks `already_funded`."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        cp_app = create_control_plane_app(store=cp_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client:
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
                agent_keys = load_agent_keys()
                addr_signed = {
                    "street": "742 Evergreen Ter",
                    "city": "Springfield",
                    "state": "IL",
                    "zip_code": "62704",
                    "replace_mailing": False,
                }
                addr_tok = issue_approval_token(
                    aud="address_change",
                    sub="CUST001",
                    act="address_change",
                    values=addr_signed,
                    steps=[
                        {"type": "consent", "at": "2026-03-16T00:00:00Z"},
                        {"type": "otp", "at": "2026-03-16T00:00:05Z"},
                    ],
                    policy_hash="sha256:test",
                    request_id="req_2c_addr",
                )

                # 1. Attacker swaps executed `street` while passing signed `approved_values`
                tampered_resp = await core_client.post(
                    "/customers/CUST001/address",
                    headers={
                        HEADER_AGENT_KEY: str(agent_keys["address_change"]["key"]),
                        HEADER_IDENTITY: issue_identity_token("CUST001", "customer"),
                        HEADER_APPROVAL: addr_tok,
                        HEADER_IDEMPOTENCY_STEP: "address_change",
                        HEADER_REQUEST_ID: "req_2c_addr",
                    },
                    json={
                        "street": "999 Attacker St",
                        "city": "Springfield",
                        "state": "IL",
                        "zip_code": "62704",
                        "replace_mailing": False,
                        "approved_values": addr_signed,
                    },
                )
                assert tampered_resp.status_code == 403, tampered_resp.text

                # 2. Unapproved idempotency step name is rejected even with valid values
                bad_step_tok = issue_approval_token(
                    aud="address_change",
                    sub="CUST001",
                    act="address_change",
                    values=addr_signed,
                    steps=[
                        {"type": "consent", "at": "2026-03-16T00:00:00Z"},
                        {"type": "otp", "at": "2026-03-16T00:00:05Z"},
                    ],
                    policy_hash="sha256:test",
                    request_id="req_2c_step",
                )
                bad_step_resp = await core_client.post(
                    "/customers/CUST001/address",
                    headers={
                        HEADER_AGENT_KEY: str(agent_keys["address_change"]["key"]),
                        HEADER_IDENTITY: issue_identity_token("CUST001", "customer"),
                        HEADER_APPROVAL: bad_step_tok,
                        HEADER_IDEMPOTENCY_STEP: "arbitrary_step_99",
                        HEADER_REQUEST_ID: "req_2c_step",
                    },
                    json=addr_signed,
                )
                assert bad_step_resp.status_code == 403, bad_step_resp.text

                # 3. Caller claiming `already_funded=True` without `(jti, "fund")` cannot mint money
                before_accts = await core_store.backend.select_rows(
                    "accounts", where={"customer_id": "CUST002"}
                )
                before_total = sum(float(a["balance"]) for a in before_accts)

                open_vals = {
                    "account_type": "savings",
                    "initial_deposit": "500.00",
                    "funding_account_id": "ACC-2001",
                }
                open_tok = issue_approval_token(
                    aud="open_account",
                    sub="CUST002",
                    act="open_account",
                    values=open_vals,
                    steps=[{"type": "consent", "at": "2026-03-16T00:00:00Z"}],
                    policy_hash="sha256:test",
                    request_id="req_2c_open",
                )
                await core_client.post(
                    "/accounts/open",
                    headers={
                        HEADER_AGENT_KEY: str(agent_keys["open_account"]["key"]),
                        HEADER_IDENTITY: issue_identity_token("CUST002", "customer"),
                        HEADER_APPROVAL: open_tok,
                        HEADER_IDEMPOTENCY_STEP: "open",
                        HEADER_REQUEST_ID: "req_2c_open",
                    },
                    json={**open_vals, "already_funded": True},
                )
                after_accts = await core_store.backend.select_rows(
                    "accounts", where={"customer_id": "CUST002"}
                )
                after_total = sum(float(a["balance"]) for a in after_accts)
                assert after_total == pytest.approx(before_total), (
                    f"already_funded=True minted money ({before_total} -> {after_total})"
                )


# ---------------------------------------------------------------------------
# Step 2.d: Form path uses approved unsuspended catalog only & re-checks status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2d_form_path_rejects_unapproved_and_rechecks_catalog_before_execute(
    tmp_path: Path,
) -> None:
    """Step 2.d: Form path blocks `pending` rows and re-checks catalog status before `execute`."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        core_store = CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=rec_client)
        await core_store.initialize(seed=True)
        core_app = create_core_app(store=core_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app), base_url="http://core"
        ) as core_client:
            cp_kwargs: dict[str, Any] = {
                "backend": InMemoryBackend(CONTROL_PLANE_METADATA),
                "records_client": rec_client,
            }
            sig_params = inspect.signature(ControlPlaneStore.__init__).parameters
            if "core_client" in sig_params:
                cp_kwargs["core_client"] = core_client
            if "otp_generator" in sig_params:
                cp_kwargs["otp_generator"] = lambda: "222333"
            cp_store = ControlPlaneStore(**cp_kwargs)
            await cp_store.initialize()
            cp_app = create_control_plane_app(store=cp_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
                ) as cp_client,
                wired_phone_egress(
                    cp_client=cp_client,
                    rec_client=rec_client,
                    core_client=core_client,
                    cp_store=cp_store,
                ) as (_, _),
            ):
                core_store.control_plane_client = cp_client

                # Register mail_hold in PENDING state only (no seeded approvals)
                cards_by_name = {
                    str(c["name"]): c for c in build_specialist_card_dicts(docker_urls=False)
                }
                reg_mh = await cp_client.post(
                    "/catalog/register",
                    headers=_svc_headers("registrar"),
                    json={
                        "card": cards_by_name["mail_hold"],
                        "image_digest": "sha256:pending:mail_hold",
                    },
                )
                assert reg_mh.status_code == 200
                assert reg_mh.json()["status"] == "pending"

                # Baseline-approve address_change
                await apply_baseline_to_store(
                    cp_store,
                    internal_cards=[cards_by_name["address_change"]],
                    image_digest="sha256:ok:address_change",
                )
                reg_ac = await cp_client.post(
                    "/catalog/register",
                    headers=_svc_headers("registrar"),
                    json={
                        "card": cards_by_name["address_change"],
                        "image_digest": "sha256:ok:address_change",
                    },
                )
                assert reg_ac.json()["status"] == "approved"

                mh_app = create_mail_hold_app(core_client=core_client, records_client=rec_client)
                conv_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
                await conv_store.initialize()

                async with (
                    wired_model_gateway(rec_client=rec_client, cp_client=cp_client) as gw_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=mh_app), base_url="http://mail-hold"
                    ) as mh_client,
                ):
                    ac_app = create_address_change_app(
                        core_client=core_client,
                        records_client=rec_client,
                        gateway_http_client=gw_client,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ac_app),
                        base_url="http://address-change",
                    ) as ac_client:
                        orch_app = create_orchestrator_app(
                            control_plane_client=cp_client,
                            core_client=core_client,
                            records_client=rec_client,
                            specialist_clients={
                                "mail_hold": mh_client,
                                "address_change": ac_client,
                            },
                            llm=ScriptedLlm([say_step("ok")]),
                        )
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=orch_app),
                            base_url="http://orchestrator",
                        ) as orch_client:
                            chan_app = create_channel_app(
                                store=conv_store,
                                orchestrator_http_client=orch_client,
                                control_plane_client=cp_client,
                                records_client=rec_client,
                            )
                            async with httpx.AsyncClient(
                                transport=httpx.ASGITransport(app=chan_app),
                                base_url="http://channel",
                            ) as chan_client:
                                hdrs = customer_headers("CUST001")
                                conv1 = (
                                    await chan_client.post("/conversations", headers=hdrs)
                                ).json()["conversation_id"]

                                # 1. Submitting form for `pending` mail_hold must NOT execute
                                r_pending = await chan_client.post(
                                    f"/conversations/{conv1}/messages",
                                    headers=hdrs,
                                    json={
                                        "mode": "form",
                                        "skill": "mail_hold",
                                        "form_data": {
                                            "start_date": "2026-07-01",
                                            "end_date": "2026-07-10",
                                        },
                                    },
                                )
                                assert r_pending.json()["status"] != "completed"
                                assert await core_store.backend.select_rows("mail_holds") == []

                                # 2. Prepare address_change, suspend before execute, then approve
                                conv2 = (
                                    await chan_client.post("/conversations", headers=hdrs)
                                ).json()["conversation_id"]
                                r_prep = await chan_client.post(
                                    f"/conversations/{conv2}/messages",
                                    headers=hdrs,
                                    json={
                                        "mode": "form",
                                        "skill": "address_change",
                                        "form_data": {
                                            "street": "742 Evergreen Ter",
                                            "city": "Springfield",
                                            "state": "IL",
                                            "zip_code": "62704",
                                            "replace_mailing": False,
                                        },
                                    },
                                )
                                prep_body = r_prep.json()
                                assert prep_body["status"] == "input_required"
                                appr_id = prep_body["approval_card"]["approval_id"]

                                # Suspend address_change mid-flight!
                                susp_resp = await cp_client.post(
                                    "/catalog/address_change/suspend",
                                    headers=_staff_headers("dana", "risk"),
                                    json={"reason": "emergency_kill_switch"},
                                )
                                assert susp_resp.status_code == 200

                                await chan_client.post(
                                    f"/conversations/{conv2}/consent",
                                    headers=hdrs,
                                    json={"approval_id": appr_id, "decision": "approve"},
                                )
                                # Read OTP code if legacy or use deterministic generator 222333
                                appr_row = await cp_store.backend.select_one(
                                    "approvals", where={"approval_id": appr_id}
                                )
                                code_to_use = str((appr_row or {}).get("otp_code") or "222333")
                                await chan_client.post(
                                    f"/conversations/{conv2}/otp",
                                    headers=hdrs,
                                    json={"approval_id": appr_id, "code": code_to_use},
                                )

                                primary_addr = await core_store.backend.select_one(
                                    "addresses",
                                    where={"customer_id": "CUST001", "type": "primary"},
                                )
                                assert primary_addr is not None
                                assert primary_addr["street"] != "742 Evergreen Ter", (
                                    "Suspended specialist executed without re-checking catalog"
                                )


# ---------------------------------------------------------------------------
# Step 2.e: Policy facts come from Core; missing facts stop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2e_policy_facts_come_from_core_and_missing_facts_stop(
    tmp_path: Path,
) -> None:
    """Step 2.e: Policy uses Core facts (ignoring spoofed caller facts) and stops on missing."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        core_store = CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=rec_client)
        await core_store.initialize(seed=True)
        core_app = create_core_app(store=core_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app), base_url="http://core"
        ) as core_client:
            cp_kwargs: dict[str, Any] = {
                "backend": InMemoryBackend(CONTROL_PLANE_METADATA),
                "records_client": rec_client,
            }
            if "core_client" in inspect.signature(ControlPlaneStore.__init__).parameters:
                cp_kwargs["core_client"] = core_client
            cp_store = ControlPlaneStore(**cp_kwargs)
            await cp_store.initialize()
            cp_app = create_control_plane_app(store=cp_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
                ) as cp_client,
                wired_phone_egress(
                    cp_client=cp_client,
                    rec_client=rec_client,
                    core_client=core_client,
                    cp_store=cp_store,
                ) as (_, _),
            ):
                core_store.control_plane_client = cp_client

                # 1. Spoofed balance=0.00 cannot evade staff gate on ACC-1001 ($5,200.00 in Core)
                appr_resp = await cp_client.post(
                    "/approvals",
                    headers={
                        **_svc_headers("orchestrator"),
                        HEADER_IDENTITY: issue_identity_token("CUST001", "customer"),
                    },
                    json={
                        "request_id": "req_2e_spoof",
                        "conversation_id": "conv_2e",
                        "customer_id": "CUST001",
                        "specialist": "close_account",
                        "action": "close_account",
                        "values": {
                            "account_id": "ACC-1001",
                            "payout_account_id": "ACC-1002",
                            "amount": "5200.00",
                            "reason": "voluntary",
                        },
                        "facts": {
                            "balance": "0.00",
                            "address_changed_days": 365,
                            "reason": "voluntary",
                        },
                    },
                )
                assert appr_resp.status_code == 200, appr_resp.text
                appr_body = appr_resp.json()
                assert "staff" in appr_body["required_steps"], (
                    f"Spoofed facts bypassed staff approval: {appr_body}"
                )
                assert appr_body["callback_required"] is True

                # 2. Missing facts on close_account stops
                missing_resp = await cp_client.post(
                    "/policy/decide",
                    headers=_svc_headers("orchestrator"),
                    json={"action": "close_account", "facts": {}},
                )
                assert missing_resp.status_code == 200, missing_resp.text
                assert missing_resp.json()["stopped"] is True


# ---------------------------------------------------------------------------
# Step 2.f: Revocation fails closed; `/catalog/revoked-keys` publishes hashes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2f_revocation_fails_closed_and_publishes_key_hashes_only(
    tmp_path: Path,
) -> None:
    """Step 2.f: `/catalog/revoked-keys` exposes SHA-256 hashes only; non-2xx fails closed."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        cp_app = create_control_plane_app(store=cp_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client:
            await _seed_approved_specialists_over_http(cp_store, cp_client)
            susp = await cp_client.post(
                "/catalog/address_change/suspend",
                headers=_staff_headers("dana", "risk"),
                json={"reason": "test_revocation"},
            )
            assert susp.status_code == 200

            rev_resp = await cp_client.get("/catalog/revoked-keys", headers=_svc_headers("core"))
            assert rev_resp.status_code == 200, rev_resp.text
            raw_agent_key = str(load_agent_keys()["address_change"]["key"])
            raw_model_key = str(load_model_keys()["address_change"])
            assert raw_agent_key not in rev_resp.text, (
                "Raw agent key leaked on /catalog/revoked-keys"
            )
            assert raw_model_key not in rev_resp.text, (
                "Raw model key leaked on /catalog/revoked-keys"
            )

        # Now wire Core, Egress, and Model Gateway to a broken 500 control-plane
        broken_cp = FastAPI()

        @broken_cp.get("/catalog/revoked-keys")
        async def _down() -> JSONResponse:
            return JSONResponse(status_code=500, content={"detail": "control plane unreachable"})

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=broken_cp), base_url="http://broken-cp"
        ) as broken_cp_client:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
                control_plane_client=broken_cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            egress_app = create_egress_app(
                control_plane_client=broken_cp_client,
                records_client=rec_client,
            )
            mg_app = get_litellm_proxy_app(
                control_plane_client=broken_cp_client,
                records_client=rec_client,
            )

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://core"
                ) as core_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
                ) as egress_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=mg_app), base_url="http://model-gw"
                ) as mg_client,
            ):
                r_core = await core_client.get(
                    "/customers/CUST001/handles",
                    headers={
                        HEADER_AGENT_KEY: str(load_agent_keys()["orchestrator"]["key"]),
                        HEADER_IDENTITY: issue_identity_token("CUST001", "customer"),
                    },
                )
                assert r_core.status_code in {403, 503}, (
                    f"Core failed open ({r_core.status_code}) on revocation check 500"
                )

                r_egress = await egress_client.get(
                    "/usps/address",
                    params={
                        "streetAddress": "742 Evergreen Ter",
                        "city": "Springfield",
                        "state": "IL",
                    },
                    headers={HEADER_EGRESS_KEY: load_egress_keys()["address_change"]},
                )
                assert r_egress.status_code in {403, 503}, (
                    f"Egress failed open ({r_egress.status_code}) on revocation check 500"
                )

                r_mg = await mg_client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {load_model_keys()['orchestrator']}"},
                    json={
                        "model": "fs-default",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r_mg.status_code in {403, 503}, (
                    f"Model gateway failed open ({r_mg.status_code}) on revocation check 500"
                )


# ---------------------------------------------------------------------------
# Step 2.g: Egress verifies card ownership and builds outbound body from scratch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2g_egress_refuses_unowned_card_token_and_rebuilds_body_from_scratch(
    tmp_path: Path,
) -> None:
    """Step 2.g: Egress refuses unowned card tokens before vendor call and omits contextId/text."""
    from a2a.types import AgentSkill

    captured_vendor_bodies: list[dict[str, Any]] = []
    vendor_app = FastAPI()

    @vendor_app.post("/")
    async def _mock_vendor(request: Request) -> JSONResponse:
        body = await request.json()
        captured_vendor_bodies.append(body)
        return JSONResponse(
            status_code=200,
            content={
                "jsonrpc": "2.0",
                "id": body.get("id", "1"),
                "result": {
                    "task": {
                        "id": "t_vendor_1",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [
                            {
                                "artifactId": "a1",
                                "parts": [
                                    {
                                        "data": {
                                            "status": "completed",
                                            "receipt": {"status": "frozen"},
                                        }
                                    }
                                ],
                            }
                        ],
                    }
                },
            },
        )

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        # Seed approved card_services catalog row directly for egress test
        vendor_card = agent_card_to_dict(
            build_servicing_agent_card(
                name="card_services",
                description="External card processor",
                url="http://card-vendor",
                version="1.0.0",
                display_name="Card Services",
                owner="Apex Card Services",
                risk_tier="low",
                skills=[
                    AgentSkill(
                        id="freeze_card",
                        name="Freeze Card",
                        description="Freeze card",
                        tags=["card"],
                    )
                ],
                skill_specs={
                    "freeze_card": SkillExtensionSpec(
                        input_schema={
                            "type": "object",
                            "properties": {"card_token": {"type": "string"}},
                        },
                        data_scope=["card_token"],
                    )
                },
            )
        )
        await cp_store.backend.insert_row(
            "catalog",
            {
                "name": "card_services",
                "kind": "vendor",
                "status": "approved",
                "card": vendor_card,
                "card_sha": "sha256:vendor",
                "image_digest": "vendor_signed:v1",
                "approved_scopes": {"freeze_card": ["card_token"]},
                "broad_personal_data": False,
                "reviewed_by": "dana",
                "second_approved_by": "coo",
                "send_back_reason": None,
                "updated_at": "2026-11-09T00:00:00Z",
            },
        )
        cp_app = create_control_plane_app(store=cp_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://core"
                ) as core_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=vendor_app),
                    base_url="http://card-vendor",
                ) as v_client,
            ):
                egress_kwargs: dict[str, Any] = {
                    "control_plane_client": cp_client,
                    "records_client": rec_client,
                    "vendor_clients": {"card_services": v_client},
                }
                if "core_client" in inspect.signature(create_egress_app).parameters:
                    egress_kwargs["core_client"] = core_client
                egress_app = create_egress_app(**egress_kwargs)

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
                ) as egress_client:
                    cust1_tok = issue_identity_token("CUST001", "customer")
                    egress_hdrs = {
                        HEADER_EGRESS_KEY: load_egress_keys()["orchestrator"],
                        HEADER_IDENTITY: cust1_tok,
                        HEADER_REQUEST_ID: "req_2g",
                        HEADER_CONVERSATION_ID: "conv_secret_internal_123",
                    }

                    # 1. Unowned / raw-text card value refused BEFORE calling vendor
                    bad_rpc = {
                        "jsonrpc": "2.0",
                        "id": str(uuid.uuid4()),
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "messageId": str(uuid.uuid4()),
                                "role": "ROLE_USER",
                                "contextId": "conv_secret_internal_123",
                                "parts": [
                                    {
                                        "data": {
                                            "mode": "execute",
                                            "skill": "freeze_card",
                                            "values": {"card_token": "tok_cc_unowned_9999"},
                                        }
                                    },
                                    {"text": "freeze my friend's card please"},
                                ],
                            },
                            "metadata": {META_IDENTITY: cust1_tok},
                        },
                    }
                    r_bad = await egress_client.post(
                        "/vendor/card_services/a2a", json=bad_rpc, headers=egress_hdrs
                    )
                    assert r_bad.status_code == 403, r_bad.text
                    assert captured_vendor_bodies == [], (
                        "Unowned card_token reached vendor before refusal"
                    )

                    # 2. Owned card_token (`tok_cc_4821` for CUST001) succeeds with scratch body
                    good_rpc = {
                        "jsonrpc": "2.0",
                        "id": str(uuid.uuid4()),
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "messageId": str(uuid.uuid4()),
                                "role": "ROLE_USER",
                                "contextId": "conv_secret_internal_123",
                                "parts": [
                                    {
                                        "data": {
                                            "mode": "execute",
                                            "skill": "freeze_card",
                                            "values": {"card_token": "tok_cc_4821"},
                                        }
                                    },
                                    {"text": "confidential customer narrative"},
                                ],
                            },
                            "metadata": {META_IDENTITY: cust1_tok, "extra_secret": "leak"},
                        },
                    }
                    r_good = await egress_client.post(
                        "/vendor/card_services/a2a", json=good_rpc, headers=egress_hdrs
                    )
                    assert r_good.status_code == 200, r_good.text
                    assert len(captured_vendor_bodies) == 1
                    sent = captured_vendor_bodies[0]
                    sent_json = json.dumps(sent)
                    assert "contextId" not in sent_json
                    assert "conv_secret_internal_123" not in sent_json
                    assert "confidential customer narrative" not in sent_json
                    sent_parts = sent["params"]["message"]["parts"]
                    assert len(sent_parts) == 1 and "text" not in sent_parts[0]


# ---------------------------------------------------------------------------
# Step 2.h: Sanctions screens Core name, stops on missing files, neutral msg
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2h_sanctions_screens_core_name_stops_on_missing_files_and_hides_reason(
    tmp_path: Path,
) -> None:
    """Step 2.h: Sanctions screens Core `full_name`, stops on missing files, hides reason."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        cp_app = create_control_plane_app(store=cp_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            # Set CUST003's name in Core to sanctioned "Viktor Dragunov"
            await core_store.backend.update_rows(
                "customers",
                where={"customer_id": "CUST003"},
                values={"full_name": "Viktor Dragunov"},
            )
            core_app = create_core_app(store=core_store)
            await _seed_approved_specialists_over_http(cp_store, cp_client)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                cp_store.core_client = core_client
                # 1. Missing sanctions.yaml or disclosure file refuses/stops
                oa_missing_sanctions = create_open_account_app(
                    core_client=core_client,
                    records_client=rec_client,
                    sanctions_path=tmp_path / "nonexistent_sanctions.yaml",
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=oa_missing_sanctions),
                    base_url="http://oa-missing",
                    headers=A2A_HEADERS,
                ) as oa_bad_client:
                    r_miss = await oa_bad_client.post(
                        "/",
                        json={
                            "jsonrpc": "2.0",
                            "id": "1",
                            "method": "SendMessage",
                            "params": {
                                "message": {
                                    "messageId": "m1",
                                    "role": "ROLE_USER",
                                    "parts": [
                                        {
                                            "data": {
                                                "mode": "prepare",
                                                "skill": "open_account",
                                                "values": {
                                                    "account_type": "savings",
                                                    "initial_deposit": "500.00",
                                                },
                                            }
                                        }
                                    ],
                                },
                                "metadata": {
                                    META_IDENTITY: issue_identity_token("CUST002", "customer"),
                                    META_REQUEST_ID: "req_miss_sanc",
                                    META_CONVERSATION_ID: "conv_miss_sanc",
                                },
                            },
                        },
                    )
                    res_miss = extract_result(r_miss.json())
                    assert res_miss.get("status") in {"stopped", "refused"}, (
                        f"Missing sanctions.yaml failed open: {res_miss}"
                    )

                # 2. Sanctioned customer in Core cannot evade with `applicant_name="Jane Clean"`,
                #    and customer gets neutral wording while staff sees sanctions reason.
                oa_app = create_open_account_app(core_client=core_client, records_client=rec_client)
                conv_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
                await conv_store.initialize()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=oa_app), base_url="http://open-account"
                ) as oa_client:
                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        specialist_clients={"open_account": oa_client},
                        llm=ScriptedLlm(
                            [
                                call_tool_step(
                                    "open_account",
                                    {
                                        "account_type": "savings",
                                        "initial_deposit": "500.00",
                                        "applicant_name": "Jane Clean",
                                    },
                                ),
                                say_step("Submitted."),
                            ]
                        ),
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=orch_app),
                        base_url="http://orchestrator",
                    ) as orch_client:
                        chan_app = create_channel_app(
                            store=conv_store,
                            orchestrator_http_client=orch_client,
                            control_plane_client=cp_client,
                            records_client=rec_client,
                        )
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=chan_app),
                            base_url="http://channel",
                        ) as chan_client:
                            hdrs3 = customer_headers("CUST003")
                            cid = (await chan_client.post("/conversations", headers=hdrs3)).json()[
                                "conversation_id"
                            ]
                            msg_resp = await chan_client.post(
                                f"/conversations/{cid}/messages",
                                headers=hdrs3,
                                json={"message": "Open a savings account with $500"},
                            )
                            body = msg_resp.json()
                            assert body["status"] == "stopped", body
                            reply_lower = str(body.get("response") or "").lower()
                            assert "sanction" not in reply_lower, (
                                f"Sanctions hit tipped off customer: {body.get('response')!r}"
                            )
                            q_resp = await cp_client.get(
                                "/queue", headers=_staff_headers("priya", "ops")
                            )
                            assert q_resp.status_code == 200
                            assert "sanctions" in q_resp.text.lower()


# ---------------------------------------------------------------------------
# Step 2.i: CLI tools do not use `web_identity.ed25519`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_2i_cli_tools_succeed_without_web_identity_private_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 2.i: `register_agents` & `auditor_check` work without `web_identity.ed25519`."""
    isolated_secrets = tmp_path / "secrets_no_web_priv"
    write_all_keys(isolated_secrets)
    (isolated_secrets / "web_identity.ed25519").unlink()
    monkeypatch.setenv("FS_SECRETS_DIR", str(isolated_secrets))

    vendor_app = FastAPI()

    @vendor_app.get("/reconciliation")
    async def _v_recon() -> dict[str, Any]:
        return {"calls": [], "cards": []}

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        cp_app = create_control_plane_app(store=cp_store)

        core_store = CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=rec_client)
        await core_store.initialize(seed=True)
        core_app = create_core_app(store=core_store)

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
            ) as cp_client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=vendor_app), base_url="http://card-vendor"
            ) as v_client,
        ):
            core_store.control_plane_client = cp_client
            rows = await register_all_via_http(
                "http://control-plane",
                apply_baseline=True,
                client=cp_client,
            )
            assert len(rows) == 4
            assert all(r["status"] == "approved" for r in rows)

            from scripts.anchor_writer import write_anchor_once

            egress_app = create_egress_app(
                control_plane_client=cp_client,
                records_client=rec_client,
                core_client=core_client,
                vendor_clients={"card_services": v_client},
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
            ) as eg_client:
                await write_anchor_once(
                    records_client=rec_client, anchor_path=tmp_path / "anchors.log"
                )
                report = await _run_against_http(
                    "http://records",
                    "http://control-plane",
                    "http://core",
                    egress_url="http://egress",
                    anchor_path=tmp_path / "anchors.log",
                    records_client=rec_client,
                    control_plane_client=cp_client,
                    core_client=core_client,
                    egress_client=eg_client,
                )
                assert report["passed"] is True


# ---------------------------------------------------------------------------
# Step 3.a-c: Auditor catches missing `token_issued` & missing sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_3abc_auditor_catches_unapproved_actions_and_missing_sources(
    tmp_path: Path,
) -> None:
    """Step 3.a-c: Auditor matches every receipt `approval_jti` to `token_issued` and sources."""
    from scripts.anchor_writer import write_anchor_once

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(
        store=rec_store,
        control_plane_client=make_sync_cp_client(),
        # Intentionally leave core_client and egress_client unset first to verify 3.c
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        await write_anchor_once(records_client=rec_client, anchor_path=tmp_path / "anchors.log")
        # 1. Missing core / vendor source must fail the auditor check
        r_missing_src = await rec_client.get(
            "/auditor-check", headers=_staff_headers("auditor", "auditor")
        )
        assert r_missing_src.status_code == 200
        assert r_missing_src.json()["passed"] is False, (
            f"Auditor passed despite missing core and vendor sources: {r_missing_src.json()}"
        )

    # 2. Now wire core, control-plane, and vendor, and plant an unapproved open_account receipt
    vendor_app = FastAPI()

    @vendor_app.get("/reconciliation")
    async def _v_recon() -> dict[str, Any]:
        return {"calls": [], "cards": []}

    rec_init_http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    )
    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_init_http
    )
    await cp_store.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA), records_client=rec_init_http
    )
    await core_store.initialize(seed=True)
    await rec_init_http.aclose()
    await core_store.backend.insert_row(
        "receipts",
        {
            "receipt_id": "rcpt_unapproved_open",
            "action": "open_account",
            "customer_id": "CUST002",
            "before": {},
            "after": {"account_id": "ACC-9999"},
            "at": "2026-11-09T01:00:00Z",
            "approval_jti": "jti_forged_never_issued",
        },
    )
    core_app = create_core_app(store=core_store)

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app), base_url="http://core"
        ) as core_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=vendor_app), base_url="http://card-vendor"
        ) as v_client,
    ):
        cp_store.records_client = None
        core_store.control_plane_client = cp_client
        rec_store2 = RecordsStore(
            backend=InMemoryBackend(RECORDS_METADATA),
            anchor_path=tmp_path / "anchors2.log",
        )
        await rec_store2.initialize()
        egress_app2 = create_egress_app(
            control_plane_client=cp_client,
            records_client=httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=create_records_app(store=rec_store2, control_plane_client=cp_client)
                ),
                base_url="http://records2",
            ),
            core_client=core_client,
            vendor_clients={"card_services": v_client},
        )
        eg_client2 = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=egress_app2), base_url="http://egress"
        )
        rec_app2 = create_records_app(
            store=rec_store2,
            control_plane_client=cp_client,
            core_client=core_client,
            egress_client=eg_client2,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app2), base_url="http://records2"
        ) as rec_client2:
            await rec_client2.post(
                "/events",
                headers=_svc_headers("control_plane"),
                json={
                    "request_id": "req_unappr",
                    "conversation_id": "conv_unappr",
                    "type": "policy_decided",
                    "actor": {"kind": "service", "id": "control_plane"},
                    "data": {
                        "action": "open_account",
                        "required_steps": ["consent"],
                        "stopped": False,
                    },
                    "versions": {
                        "policy_hash": "sha256:p",
                        "model_alias": "fs-default",
                        "model_upstream": "scripted",
                        "agent_cards": {},
                        "image_digests": {},
                    },
                },
            )
            await rec_client2.post(
                "/events",
                headers=_svc_headers("core"),
                json={
                    "request_id": "req_unappr",
                    "conversation_id": "conv_unappr",
                    "type": "receipt",
                    "actor": {"kind": "service", "id": "core"},
                    "data": {
                        "receipt_id": "rcpt_unapproved_open",
                        "action": "open_account",
                        "approval_jti": "jti_forged_never_issued",
                    },
                    "versions": {
                        "policy_hash": "sha256:p",
                        "model_alias": "fs-default",
                        "model_upstream": "scripted",
                        "agent_cards": {},
                        "image_digests": {},
                    },
                },
            )
            await write_anchor_once(
                records_client=rec_client2, anchor_path=tmp_path / "anchors2.log"
            )
            audit_resp = await rec_client2.get(
                "/auditor-check", headers=_staff_headers("auditor", "auditor")
            )
            assert audit_resp.status_code == 200
            report = audit_resp.json()
            assert report["missing_approvals_count"] >= 1, (
                f"Auditor missed unapproved open_account receipt: {report}"
            )
            assert report["passed"] is False


# ---------------------------------------------------------------------------
# Step 3.d-f: Records caller binding, table signing, anchors, HMAC, prompts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e1_3def_records_binds_actor_signs_all_tables_verifies_anchors_and_pseudonymizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 3.d-f: Records binds caller, signs all tables, pseudonymizes `CUST*`, hides prompts."""
    rec_db = tmp_path / "records.db"
    cp_db = tmp_path / "control_plane.db"
    core_db = tmp_path / "core.db"

    rec_store = RecordsStore(
        backend=SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{rec_db}"),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    cp_backend = SqlBackend(CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{cp_db}")
    await cp_backend.initialize()
    core_backend = SqlBackend(CORE_METADATA, f"sqlite+aiosqlite:///{core_db}")
    await core_backend.initialize()

    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        # 1. Spoofed actor + backdated `at` + raw `CUST001` are bound/pseudonymized by server
        ev_resp = await rec_client.post(
            "/events",
            headers=_svc_headers("control_plane"),
            json={
                "request_id": "req_bind_1",
                "conversation_id": "conv_bind_1",
                "at": "1999-01-01T00:00:00Z",
                "type": "policy_decided",
                "actor": {"kind": "staff", "id": "spoofed_admin"},
                "data": {"customer_id": "CUST001", "action": "mail_hold", "required_steps": []},
                "versions": {
                    "policy_hash": "sha256:p",
                    "model_alias": "fs-default",
                    "model_upstream": "scripted",
                    "agent_cards": {},
                    "image_digests": {},
                },
            },
        )
        assert ev_resp.status_code == 200, ev_resp.text
        ev_body = ev_resp.json()
        assert ev_body["actor"] == {"kind": "service", "id": "control_plane"}
        assert not str(ev_body["at"]).startswith("1999-")
        assert "CUST001" not in json.dumps(ev_body)

        # 2. Wrong service key rejected on `/outside-calls`; `egress` succeeds and signs row
        wrong_svc = await rec_client.post(
            "/outside-calls",
            headers=_svc_headers("control_plane"),
            json={
                "vcall_id": "vcall_1",
                "request_id": "req_bind_1",
                "conversation_id": "conv_bind_1",
                "destination": "card_services",
                "skill": "freeze_card",
                "field_names": ["card_token"],
                "status_code": 200,
            },
        )
        assert wrong_svc.status_code == 403

        ok_outside = await rec_client.post(
            "/outside-calls",
            headers=_svc_headers("egress"),
            json={
                "vcall_id": "vcall_1",
                "request_id": "req_bind_1",
                "conversation_id": "conv_bind_1",
                "destination": "card_services",
                "skill": "freeze_card",
                "field_names": ["card_token"],
                "status_code": 200,
            },
        )
        assert ok_outside.status_code == 200

        # Log a model call via `model_gateway` service key
        ok_mc = await rec_client.post(
            "/model-calls",
            headers=_svc_headers("model_gateway"),
            json={
                "request_id": "req_bind_1",
                "conversation_id": "conv_bind_1",
                "agent": "orchestrator",
                "model_alias": "fs-default",
                "model_upstream": "scripted",
                "prompt_messages": [{"role": "user", "content": "secret prompt"}],
                "response_text": "secret reply",
                "tool_calls": [],
                "status": "success",
            },
        )
        assert ok_mc.status_code == 200

        # 3. `/audit-export` redacts prompts for `coo` while showing them to `auditor` and `risk`
        coo_exp = await rec_client.get("/audit-export", headers=_staff_headers("coo", "coo"))
        assert coo_exp.status_code in {200, 403}
        if coo_exp.status_code == 200:
            assert "secret prompt" not in coo_exp.text

        aud_exp = await rec_client.get(
            "/audit-export", headers=_staff_headers("auditor", "auditor")
        )
        assert aud_exp.status_code == 200
        assert "secret prompt" in aud_exp.text

        # 4. `/retention/purge` ignores caller-chosen `retention_days=1` on a 2-day-old call
        two_days_ago = (datetime.now(UTC) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
        with sqlite3.connect(rec_db) as conn:
            conn.execute("UPDATE model_calls SET at = ?", (two_days_ago,))
            conn.commit()
        await rec_client.post(
            "/retention/purge?retention_days=1",
            headers=_svc_headers("control_plane"),
        )
        mc_rows = await rec_store.backend.select_rows("model_calls")
        assert mc_rows[0]["purged"] is False, "Caller retention_days=1 purged a 2-day-old prompt"

        # 5. Tampering with `outside_calls` in SQLite is caught by `verify_all()` and CLI
        with sqlite3.connect(rec_db) as conn:
            conn.execute(
                "UPDATE outside_calls SET field_names = ?",
                (json.dumps(["card_token", "ssn"]),),
            )
            conn.commit()
        verify_resp = await rec_client.get("/verify")
        assert verify_resp.json()["valid"] is False, (
            "Unsigned/unverified outside_calls tamper went undetected"
        )
        db_report = await _run_against_db_dir(tmp_path, tmp_path / "anchors.log")
        assert db_report["passed"] is False

    await rec_store.close()
    await cp_backend.close()
    await core_backend.close()

    # 6. `hmac_customer_id` fails closed when customer HMAC key is missing (no default key)
    empty_secrets = tmp_path / "empty_secrets"
    empty_secrets.mkdir()
    monkeypatch.setenv("FS_SECRETS_DIR", str(empty_secrets))
    monkeypatch.delenv("FS_CUSTOMER_HMAC_KEY", raising=False)
    with pytest.raises(MissingKeyMaterialError):
        hmac_customer_id("CUST001")


# ---------------------------------------------------------------------------
# Step 4: Demo code out of production paths & dead routes deleted
# ---------------------------------------------------------------------------


class _FailingFreezeLlm(BaseLlm):
    model: str = "failing-freeze-llm"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del llm_request, stream
        if False:
            yield LlmResponse()
        msg = "Simulated upstream failure mentioning freeze_card"
        raise RuntimeError(msg)


@pytest.mark.asyncio
async def test_e1_4_no_demo_fallbacks_keyword_routing_or_request_fault_flags(
    tmp_path: Path,
) -> None:
    """Step 4: No `freeze_card` swallow, `'rate'` routing, fault flags, or dup routes."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        core_store = CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=rec_client)
        await core_store.initialize(seed=True)
        # Lower ACC-1001 balance to $200.00 so close_account doesn't need staff approval
        await core_store.backend.update_rows(
            "accounts", where={"account_id": "ACC-1001"}, values={"balance": "200.00"}
        )
        core_app = create_core_app(store=core_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app), base_url="http://core"
        ) as core_client:
            cp_kwargs: dict[str, Any] = {
                "backend": InMemoryBackend(CONTROL_PLANE_METADATA),
                "records_client": rec_client,
            }
            if "core_client" in inspect.signature(ControlPlaneStore.__init__).parameters:
                cp_kwargs["core_client"] = core_client
            cp_store = ControlPlaneStore(**cp_kwargs)
            await cp_store.initialize()
            cp_app = create_control_plane_app(store=cp_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
                ) as cp_client,
                wired_phone_egress(
                    cp_client=cp_client,
                    rec_client=rec_client,
                    core_client=core_client,
                    cp_store=cp_store,
                ) as (_, _),
            ):
                core_store.control_plane_client = cp_client
                await _seed_approved_specialists_over_http(cp_store, cp_client)

                # 1. Duplicate staff decision routes are gone
                r_dup1 = await cp_client.post(
                    "/approvals/appr_x/staff",
                    headers=_staff_headers("priya", "ops"),
                    json={"decision": "approve"},
                )
                assert r_dup1.status_code in {404, 405}
                r_dup2 = await cp_client.post(
                    "/queue/appr_x/decide",
                    headers=_staff_headers("priya", "ops"),
                    json={"decision": "approve"},
                )
                assert r_dup2.status_code in {404, 405}

                # 2. LLM exception mentioning `freeze_card` fails cleanly without fallback plan
                # Put a suspended card_services row in catalog to trigger the old fallback branch
                await cp_store.backend.insert_row(
                    "catalog",
                    {
                        "name": "card_services",
                        "kind": "vendor",
                        "status": "suspended",
                        "card": {
                            "name": "card_services",
                            "url": "http://localhost:8401",
                            "skills": [],
                        },
                        "card_sha": "sha256:v",
                        "image_digest": "vendor:v1",
                        "approved_scopes": {},
                        "broad_personal_data": False,
                        "reviewed_by": "dana",
                        "second_approved_by": "coo",
                        "send_back_reason": None,
                        "updated_at": "2026-11-09T00:00:00Z",
                    },
                )
                conv_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
                await conv_store.initialize()
                orch_err_app = create_orchestrator_app(
                    control_plane_client=cp_client,
                    core_client=core_client,
                    records_client=rec_client,
                    llm=_FailingFreezeLlm(),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=orch_err_app),
                    base_url="http://orch-err",
                ) as orch_err_client:
                    chan_err_app = create_channel_app(
                        store=conv_store,
                        orchestrator_http_client=orch_err_client,
                        control_plane_client=cp_client,
                        records_client=rec_client,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=chan_err_app),
                        base_url="http://chan-err",
                    ) as chan_err_client:
                        hdrs = customer_headers("CUST001")
                        cid = (await chan_err_client.post("/conversations", headers=hdrs)).json()[
                            "conversation_id"
                        ]
                        err_resp = await chan_err_client.post(
                            f"/conversations/{cid}/messages",
                            headers=hdrs,
                            json={"message": "hello"},
                        )
                        assert err_resp.json()["status"] == "failed"
                        assert err_resp.json().get("code") == "llm_error"

                # 3. Keyword `"rate"` without `request_human_handoff` does NOT open handoff
                oa_app = create_open_account_app(core_client=core_client, records_client=rec_client)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=oa_app), base_url="http://open-account"
                ) as oa_client:
                    orch_rate_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        specialist_clients={"open_account": oa_client},
                        llm=ScriptedLlm(
                            [
                                call_tool_step(
                                    "open_account",
                                    {"account_type": "savings", "initial_deposit": "500.00"},
                                ),
                                say_step("Prepared."),
                                say_step("Standard APY is 4.10%."),
                            ]
                        ),
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=orch_rate_app),
                        base_url="http://orch-rate",
                    ) as orch_rate_client:
                        chan_rate_app = create_channel_app(
                            store=conv_store,
                            orchestrator_http_client=orch_rate_client,
                            control_plane_client=cp_client,
                            records_client=rec_client,
                        )
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=chan_rate_app),
                            base_url="http://chan-rate",
                        ) as chan_rate_client:
                            hdrs2 = customer_headers("CUST002")
                            cid2 = (
                                await chan_rate_client.post("/conversations", headers=hdrs2)
                            ).json()["conversation_id"]
                            t1 = await chan_rate_client.post(
                                f"/conversations/{cid2}/messages",
                                headers=hdrs2,
                                json={"message": "Open a savings account with $500"},
                            )
                            assert t1.json()["status"] == "input_required"
                            t2 = await chan_rate_client.post(
                                f"/conversations/{cid2}/messages",
                                headers=hdrs2,
                                json={"message": "What is the interest rate?"},
                            )
                            assert t2.json().get("handoff") is None, (
                                "Keyword 'rate' opened handoff without tool call"
                            )

                # 4. `simulate_close_failure=True` in request values is ignored in production code
                ca_app = create_close_account_app(
                    core_client=core_client, records_client=rec_client
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=ca_app),
                    base_url="http://close-account",
                    headers=A2A_HEADERS,
                ) as ca_client:
                    cust1_tok = issue_identity_token("CUST001", "customer")
                    prep_rpc = {
                        "jsonrpc": "2.0",
                        "id": "c1",
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "messageId": "m_c1",
                                "role": "ROLE_USER",
                                "parts": [
                                    {
                                        "data": {
                                            "mode": "prepare",
                                            "skill": "close_account",
                                            "values": {
                                                "account_id": "ACC-1001",
                                                "payout_account_id": "ACC-1002",
                                                "reason": "voluntary",
                                                "simulate_close_failure": True,
                                            },
                                        }
                                    }
                                ],
                            },
                            "metadata": {
                                META_IDENTITY: cust1_tok,
                                META_REQUEST_ID: "req_ca_sim",
                                META_CONVERSATION_ID: "conv_ca_sim",
                            },
                        },
                    }
                    prep_res = extract_result((await ca_client.post("/", json=prep_rpc)).json())
                    assert prep_res["status"] == "ready"
                    exact_vals = prep_res["values"]
                    appr_tok = issue_approval_token(
                        aud="close_account",
                        sub="CUST001",
                        act="close_account",
                        values=exact_vals,
                        steps=[
                            {"type": "consent", "at": "2026-03-16T00:00:00Z"},
                            {"type": "otp", "at": "2026-03-16T00:00:05Z"},
                        ],
                        policy_hash="sha256:test",
                        request_id="req_ca_sim",
                    )
                    exec_rpc = {
                        "jsonrpc": "2.0",
                        "id": "c2",
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "messageId": "m_c2",
                                "role": "ROLE_USER",
                                "parts": [
                                    {
                                        "data": {
                                            "mode": "execute",
                                            "skill": "close_account",
                                            "values": {
                                                **exact_vals,
                                                "simulate_close_failure": True,
                                            },
                                        }
                                    }
                                ],
                            },
                            "metadata": {
                                META_IDENTITY: cust1_tok,
                                META_APPROVAL: appr_tok,
                                META_REQUEST_ID: "req_ca_sim",
                                META_CONVERSATION_ID: "conv_ca_sim",
                            },
                        },
                    }
                    exec_res = extract_result((await ca_client.post("/", json=exec_rpc)).json())
                    assert exec_res["status"] == "completed", (
                        f"Customer simulate_close_failure aborted close_account: {exec_res}"
                    )
