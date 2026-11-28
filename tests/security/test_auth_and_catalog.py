"""Authentication, role allowlists, revocation, four-eyes, and baseline catalog security tests."""

from __future__ import annotations

import ast
import importlib
import importlib.util
from pathlib import Path
from typing import Any

import pytest
from a2a.types import AgentSkill
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bank.channel.server import create_channel_app
from bank.common.clients import CoreClient, RecordsClient, ServiceClientError
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_AGENT_KEY, HEADER_SERVICE_KEY
from bank.common.keys import (
    REPO_ROOT,
    generate_ed25519_keypair_pem,
    hash_key_material,
    load_agent_keys,
    load_egress_keys,
    load_model_keys,
    load_private_key_pem,
    load_public_key_pem,
    load_service_keys,
    write_all_keys,
)
from bank.common.servicing import (
    ServicingPayload,
    SkillExtensionSpec,
    agent_card_to_dict,
    build_servicing_agent_card,
)
from bank.common.store import InMemoryBackend
from bank.control_plane import catalog as cp_catalog_mod
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.server import create_orchestrator_app
from bank.records.auditor import evaluate_audit_bundle
from model_gateway.litellm_provider import get_litellm_proxy_app
from scripts.anchor_writer import write_anchor_once
from scripts.register_agents import (
    build_signed_baseline_manifest,
    build_specialist_card_dicts,
    register_all_via_http,
)
from specialists.mail_hold.server import create_mail_hold_app
from specialists.mail_hold.service import handle_mail_hold
from tests.conftest import (
    ScriptedLlm,
    agent_key,
    asgi_client,
    customer_headers,
    running_servicing_stack,
    say_step,
    service_headers,
    staff_headers,
)
from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card


def _function_param_names(rel_path: str, func_name: str, class_name: str | None = None) -> set[str]:
    tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
    scope: list[ast.stmt] = tree.body
    if class_name is not None:
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                scope = node.body
                break
    for node in scope:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            return {a.arg for a in all_args}
    msg = f"{func_name} not found in {rel_path}"
    raise AssertionError(msg)


def test_one_transport_no_direct_store_or_url_branches_in_callers() -> None:
    """Callers expose zero `*_store` bypass params and use `bank/common/clients`."""
    assert importlib.util.find_spec("bank.common.clients") is not None
    clients_mod = importlib.import_module("bank.common.clients")
    for cls_name in ("ControlPlaneClient", "RecordsClient", "CoreClient", "EgressClient"):
        assert hasattr(clients_mod, cls_name), f"Missing {cls_name} in bank.common.clients"

    forbidden = {"records_store", "control_plane_store", "core_store"}
    targets: list[tuple[str, str, str | None]] = [
        ("bank/orchestrator/server.py", "create_orchestrator_app", None),
        ("bank/channel/server.py", "create_channel_app", None),
        ("bank/egress/server.py", "create_egress_app", None),
        ("bank/control_plane/store.py", "__init__", "ControlPlaneStore"),
        ("bank/core/store.py", "__init__", "CoreStore"),
        ("bank/orchestrator/toolset.py", "__init__", "ServicingToolset"),
        ("bank/orchestrator/dispatch.py", "__init__", "SpecialistDispatcher"),
        ("model_gateway/custom_auth.py", "__init__", "RevokedKeyCache"),
        ("model_gateway/custom_auth.py", "verify_model_caller_key", None),
    ]
    leaked = [
        f"{rel}:{cls or ''}.{fn}: {sorted(params & forbidden)}"
        for rel, fn, cls in targets
        if (params := _function_param_names(rel, fn, cls)) & forbidden
    ]
    assert not leaked, f"Direct-store bypass parameters remain on callers: {leaked}"


@pytest.mark.asyncio
async def test_policy_non_2xx_and_unmapped_action_stop_and_catalog_refuses_unmapped_skill(
    tmp_path: Path,
) -> None:
    """Non-2xx `/policy/decide` and unmapped skills stop; `replace_card` requires consent + OTP."""
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        cp_client = stack.control_plane_client
        orch_hdr = service_headers("orchestrator")
        rc_resp = await cp_client.post(
            "/policy/decide", json={"action": "replace_card", "facts": {}}, headers=orch_hdr
        )
        assert rc_resp.status_code == 200 and rc_resp.json()["stopped"] is False
        assert rc_resp.json()["required_steps"] == ["consent", "otp"]

        unmapped_resp = await cp_client.post(
            "/policy/decide", json={"action": "wire_international", "facts": {}}, headers=orch_hdr
        )
        assert unmapped_resp.status_code == 200 and unmapped_resp.json()["stopped"] is True

        wire_skill = AgentSkill(
            id="wire_international", name="Wire International", description="Wire", tags=["wire"]
        )
        wire_spec = SkillExtensionSpec(input_schema={"type": "object"}, data_scope=[])
        unmapped_card = agent_card_to_dict(
            build_servicing_agent_card(
                name="rogue_wire_agent",
                description="International wire agent",
                url="http://localhost:8299",
                version="1.0.0",
                display_name="Wire Agent",
                owner="Test",
                risk_tier="high",
                skills=[wire_skill],
                skill_specs={"wire_international": wire_spec},
            )
        )
        reg_unmapped = await cp_client.post(
            "/catalog/register",
            json={"card": unmapped_card, "image_digest": "sha256:wire:v1"},
            headers=service_headers("registrar"),
        )
        assert reg_unmapped.status_code == 400

        broken_cp = FastAPI()

        @broken_cp.get("/catalog/approved")
        @broken_cp.get("/catalog")
        async def _proxy_cat(request: Request) -> JSONResponse:
            r = await cp_client.get(request.url.path, headers=orch_hdr)
            return JSONResponse(status_code=r.status_code, content=r.json())

        @broken_cp.post("/policy/decide")
        async def _broken_decide() -> JSONResponse:
            return JSONResponse(status_code=500, content={"detail": "policy engine down"})

        @broken_cp.post("/handoffs")
        async def _proxy_handoff(request: Request) -> JSONResponse:
            r = await cp_client.post(
                "/handoffs",
                content=await request.body(),
                headers={**orch_hdr, "content-type": "application/json"},
            )
            return JSONResponse(status_code=r.status_code, content=r.json())

        async with asgi_client(broken_cp, "http://broken-cp") as broken_cp_client:
            orch_app = create_orchestrator_app(
                control_plane_client=broken_cp_client,
                core_client=stack.core_client,
                records_client=stack.records_client,
                specialist_clients={"mail_hold": stack.specialist_clients["mail_hold"]},
                llm=ScriptedLlm([say_step("unused")]),
            )
            async with asgi_client(orch_app, "http://orchestrator") as orch_client:
                chan_app = create_channel_app(
                    store=stack.conversation_store,
                    orchestrator_http_client=orch_client,
                    control_plane_client=cp_client,
                    records_client=stack.records_client,
                )
                async with asgi_client(chan_app, "http://channel") as chan_client:
                    hdrs = customer_headers("CUST001")
                    conv = (await chan_client.post("/conversations", headers=hdrs)).json()
                    dates = {"start_date": "2026-06-01", "end_date": "2026-06-10"}
                    form_resp = await chan_client.post(
                        f"/conversations/{conv['conversation_id']}/messages",
                        headers=hdrs,
                        json={"mode": "form", "skill": "mail_hold", "form_data": dates},
                    )
                    assert form_resp.json()["status"] != "completed"
                    assert await stack.core_store.backend.select_rows("mail_holds") == []


@pytest.mark.asyncio
async def test_channel_proxy_per_role_path_allowlist(tmp_path: Path) -> None:
    """Channel proxy restricts `/proxy/control-plane/*` and `/proxy/records/*` per staff role."""
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        forbidden_cases: list[tuple[str, str, dict[str, str]]] = [
            ("GET", "/proxy/control-plane/catalog", staff_headers("priya", "ops")),
            ("GET", "/proxy/records/audit-export", staff_headers("priya", "ops")),
            ("POST", "/proxy/control-plane/queue/appr_1/decision", staff_headers("dana", "risk")),
            ("POST", "/proxy/records/retention/purge", staff_headers("coo", "coo")),
            ("GET", "/proxy/control-plane/queue", staff_headers("auditor", "auditor")),
            ("POST", "/proxy/records/anchor", staff_headers("auditor", "auditor")),
            ("GET", "/proxy/control-plane/approvals/appr_1", staff_headers("dana", "risk")),
            ("POST", "/proxy/control-plane/policy/decide", staff_headers("dana", "risk")),
        ]
        for method, path, headers in forbidden_cases:
            resp = await stack.channel_client.request(
                method, path, headers=headers, json={} if method == "POST" else None
            )
            assert resp.status_code == 403, f"Expected 403 for {method} {path}, got {resp.text}"


@pytest.mark.asyncio
async def test_revocation_fails_closed_and_publishes_key_hashes_only(tmp_path: Path) -> None:
    """`/catalog/revoked-keys` exposes SHA-256 hashes only; non-2xx check fails closed."""
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        susp = await stack.control_plane_client.post(
            "/catalog/address_change/suspend",
            headers=staff_headers("dana", "risk"),
            json={"reason": "test_revocation"},
        )
        assert susp.status_code == 200

        rev_resp = await stack.control_plane_client.get(
            "/catalog/revoked-keys", headers=service_headers("core")
        )
        assert rev_resp.status_code == 200
        assert str(load_agent_keys()["address_change"]["key"]) not in rev_resp.text
        assert str(load_model_keys()["address_change"]) not in rev_resp.text

        broken_cp = FastAPI()

        @broken_cp.get("/catalog/revoked-keys")
        async def _down() -> JSONResponse:
            return JSONResponse(status_code=500, content={"detail": "control plane unreachable"})

        async with asgi_client(broken_cp, "http://broken-cp") as broken_cp_client:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=stack.records_client,
                control_plane_client=broken_cp_client,
            )
            await core_store.initialize(seed=True)
            egress_app = create_egress_app(
                control_plane_client=broken_cp_client, records_client=stack.records_client
            )
            mg_app = get_litellm_proxy_app(
                control_plane_client=broken_cp_client, records_client=stack.records_client
            )
            try:
                async with (
                    asgi_client(create_core_app(store=core_store), "http://core") as c_http,
                    asgi_client(egress_app, "http://egress") as eg_http,
                    asgi_client(mg_app, "http://model-gw") as mg_http,
                ):
                    r_core = await c_http.get(
                        "/customers/CUST001/handles",
                        headers={
                            HEADER_AGENT_KEY: agent_key("orchestrator"),
                            **customer_headers("CUST001"),
                        },
                    )
                    assert r_core.status_code in {403, 503}

                    r_egress = await eg_http.get(
                        "/usps/address",
                        params={"streetAddress": "742 Evergreen Ter", "city": "Springfield"},
                        headers={"x-fs-egress-key": load_egress_keys()["address_change"]},
                    )
                    assert r_egress.status_code in {403, 503}

                    r_mg = await mg_http.post(
                        "/v1/chat/completions",
                        headers={"Authorization": f"Bearer {load_model_keys()['orchestrator']}"},
                        json={
                            "model": "fs-default",
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                    assert r_mg.status_code in {403, 503}
            finally:
                await mg_app.aclose()
                await core_store.close()


@pytest.mark.asyncio
async def test_four_eyes_not_forgeable_and_vendor_rejects_unsigned_card(tmp_path: Path) -> None:
    """Four-eyes cannot be bypassed via `seed_approval`, digest change resets to `pending`,
    unsigned vendor cards are rejected, and baseline replay refuses modified rows (`409`).
    """
    async with running_servicing_stack(
        tmp_path, apply_baseline=False, with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        cp_http = stack.control_plane_client
        reg_hdr = service_headers("registrar")
        dana_hdr = staff_headers("dana", "risk")
        coo_hdr = staff_headers("coo", "coo")
        mail_hold_card = {c["name"]: c for c in build_specialist_card_dicts()}["mail_hold"]

        reg_resp = await cp_http.post(
            "/catalog/register",
            headers=reg_hdr,
            json={
                "card": mail_hold_card,
                "image_digest": "sha256:digest_v1",
                "seed_approval": True,
            },
        )
        if reg_resp.status_code == 422:
            reg_resp = await cp_http.post(
                "/catalog/register",
                headers=reg_hdr,
                json={"card": mail_hold_card, "image_digest": "sha256:digest_v1"},
            )
        assert reg_resp.status_code == 200 and reg_resp.json()["status"] == "pending"
        mh_sha = reg_resp.json()["card_sha"]

        rev_resp = await cp_http.post(
            "/catalog/mail_hold/review",
            headers=dana_hdr,
            json={"card_sha": mh_sha, "decision": "approve", "data_scopes": {"mail_hold": []}},
        )
        assert rev_resp.status_code == 200
        coo_resp = await cp_http.post(
            "/catalog/mail_hold/second-approval",
            headers=coo_hdr,
            json={"card_sha": mh_sha, "decision": "approve"},
        )
        assert coo_resp.status_code == 200 and coo_resp.json()["status"] == "approved"

        re_reg = await cp_http.post(
            "/catalog/register",
            headers=reg_hdr,
            json={"card": mail_hold_card, "image_digest": "sha256:digest_v2_changed"},
        )
        assert re_reg.status_code == 200 and re_reg.json()["status"] == "pending"

        signed_vendor = build_python_signed_vendor_card(version="1.0.0")
        v_resp = await cp_http.post(
            "/catalog/vendor-cards",
            headers=dana_hdr,
            json={"card": signed_vendor, "image_digest": "sha256:vendor_v1", "seed_approval": True},
        )
        if v_resp.status_code == 422:
            v_resp = await cp_http.post(
                "/catalog/vendor-cards",
                headers=dana_hdr,
                json={"card": signed_vendor, "image_digest": "sha256:vendor_v1"},
            )
        assert v_resp.status_code == 200 and v_resp.json()["status"] == "pending"

        unsigned_vendor = {k: v for k, v in signed_vendor.items() if k != "signatures"}
        overwrite_vendor = await cp_http.post(
            "/catalog/register",
            headers=reg_hdr,
            json={"card": unsigned_vendor, "image_digest": "sha256:unsigned_fake"},
        )
        assert overwrite_vendor.status_code == 400

        with pytest.raises(ServiceClientError) as exc_info:
            await register_all_via_http("http://control-plane", apply_baseline=True, client=cp_http)
        assert exc_info.value.status_code == 409

        fresh_cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA),
            records_client=RecordsClient(
                http_client=stack.records_client, caller_service="control_plane"
            ),
            core_client=CoreClient(http_client=stack.core_client, caller_agent="control_plane"),
        )
        await fresh_cp_store.initialize()
        async with asgi_client(
            create_control_plane_app(store=fresh_cp_store), "http://control-plane"
        ) as fresh_cp_http:
            await register_all_via_http(
                "http://control-plane", apply_baseline=True, client=fresh_cp_http
            )
        await fresh_cp_store.close()

        events = await stack.records_store.backend.select_rows("events", order_by="seq")
        baseline_actors = {
            f"{(e.get('actor') or {}).get('kind')}:{(e.get('actor') or {}).get('id')}"
            for e in events
            if e.get("type") == "catalog_baseline_approved"
        }
        assert "service:deployer" in baseline_actors


@pytest.mark.asyncio
async def test_narrowed_service_keys_and_service_key_revocation(tmp_path: Path) -> None:
    """Core customer routes require customer identity; channel key cannot read another customer's
    approval; records enforces per-writer event types; service key revocation is enforced.
    """
    async with running_servicing_stack(
        tmp_path, apply_baseline=False, with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        cp_http = stack.control_plane_client
        core_http = stack.core_client
        rec_http = stack.records_client
        cp_agent_hdr = {HEADER_AGENT_KEY: agent_key("control_plane")}

        assert (
            await core_http.get("/customers/CUST001/facts", headers=cp_agent_hdr)
        ).status_code == 401
        assert (
            await core_http.get(
                "/customers/CUST001/handles",
                params={"conversation_id": "conv_1"},
                headers=cp_agent_hdr,
            )
        ).status_code == 401

        cust1_hdr = customer_headers("CUST001")
        cust2_hdr = customer_headers("CUST002")
        create_resp = await cp_http.post(
            "/approvals",
            headers={**service_headers("orchestrator"), **cust1_hdr},
            json={
                "request_id": "req_narrow",
                "conversation_id": "conv_narrow",
                "customer_id": "CUST001",
                "action": "address_change",
                "specialist": "address_change",
                "values": {"street": "10 Main St"},
                "facts": {},
            },
        )
        assert create_resp.status_code == 200
        approval_id = create_resp.json()["approval_id"]
        chan_hdr = service_headers("channel")

        assert (await cp_http.get(f"/approvals/{approval_id}", headers=chan_hdr)).status_code in {
            401,
            403,
        }
        assert (
            await cp_http.get(f"/approvals/{approval_id}", headers={**chan_hdr, **cust2_hdr})
        ).status_code == 403
        assert (
            await cp_http.post(
                f"/approvals/{approval_id}/otp/send",
                headers={**chan_hdr, **cust2_hdr},
                json={"phone": "555-0101"},
            )
        ).status_code == 403

        forged_data = {"jti": "jti_forged", "action": "close_account", "agent": "close_account"}
        forged_body = {
            "request_id": "req_forged",
            "conversation_id": "conv_forged",
            "type": "token_issued",
            "data": forged_data,
        }
        assert (
            await rec_http.post("/events", headers=service_headers("egress"), json=forged_body)
        ).status_code == 403

        egress_svc_key = load_service_keys()["egress"]
        await stack.control_plane_store.revoke_key_hash(
            key_hash=hash_key_material(egress_svc_key), agent_name="egress", reason="compromised"
        )
        eg_hdr = {HEADER_SERVICE_KEY: egress_svc_key}
        assert (await cp_http.get("/catalog", headers=eg_hdr)).status_code == 403
        rev_body = {
            "request_id": "req_rev",
            "conversation_id": "conv_rev",
            "type": "blocked_attempt",
            "data": {"reason": "test"},
        }
        assert (await rec_http.post("/events", headers=eg_hdr, json=rev_body)).status_code == 403


@pytest.mark.asyncio
async def test_control_plane_no_session_login_no_cookie_auth_no_ui_key_copy_no_seed(
    tmp_path: Path,
) -> None:
    """Control plane deletes `/api/session`, cookie auth, `services/ui.yaml`, and seed bypasses."""
    fresh_secrets = tmp_path / "secrets"
    write_all_keys(fresh_secrets)
    assert not (fresh_secrets / "services" / "ui.yaml").exists()
    assert not hasattr(cp_catalog_mod, "seed_catalog_approval")

    async with running_servicing_stack(
        tmp_path, apply_baseline=False, with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        cp_http = stack.control_plane_client
        login_resp = await cp_http.post(
            "/api/session", json={"username": "dana", "password": "password123"}
        )
        assert login_resp.status_code in {404, 405}

        dana_cookie = {"Cookie": f"fs_identity={issue_identity_token('dana', 'risk')}"}
        signed_v1 = build_python_signed_vendor_card("1")
        assert (
            await cp_http.post(
                "/catalog/vendor-cards", headers=dana_cookie, json={"card": signed_v1}
            )
        ).status_code == 401
        rev_json = {
            "card_sha": "sha_dummy",
            "decision": "approve",
            "data_scopes": {"freeze_card": ["card_token"]},
        }
        assert (
            await cp_http.post("/catalog/card_services/review", headers=dana_cookie, json=rev_json)
        ).status_code == 401


@pytest.mark.asyncio
async def test_deployer_signed_baseline_four_eyes_for_changes_and_auditor_separation(
    tmp_path: Path,
) -> None:
    """`POST /catalog/baseline` verifies deployer Ed25519 signature, records `deployer` actor,
    and auditor separates baseline approvals from post-baseline four-eyes approvals.
    """
    assert load_private_key_pem("deployer") and load_public_key_pem("deployer")
    async with running_servicing_stack(
        tmp_path, apply_baseline=False, with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        rec_http, rec_store = stack.records_client, stack.records_store
        cp_http, cp_store = stack.control_plane_client, stack.control_plane_store
        anchor_log = tmp_path / "anchors.log"
        await write_anchor_once(records_client=rec_http, anchor_path=anchor_log)

        signed_v1 = build_python_signed_vendor_card("1")
        reg_hdr = service_headers("registrar")
        rogue_priv, _ = generate_ed25519_keypair_pem()
        bad_resp = await cp_http.post(
            "/catalog/baseline",
            headers=reg_hdr,
            json=build_signed_baseline_manifest(
                vendor_card=signed_v1, deployer_private_key_pem=rogue_priv
            ),
        )
        assert bad_resp.status_code in {400, 403}

        ok_resp = await cp_http.post(
            "/catalog/baseline",
            headers=reg_hdr,
            json=build_signed_baseline_manifest(docker_urls=True, vendor_card=signed_v1),
        )
        assert ok_resp.status_code == 200
        approved_names = {a["name"] for a in ok_resp.json()["agents"] if a["status"] == "approved"}
        assert approved_names == {
            "address_change",
            "mail_hold",
            "open_account",
            "close_account",
            "card_services",
        }

        events = await rec_store.backend.select_rows("events", order_by="seq")
        baseline_evs = [e for e in events if e["type"] == "catalog_baseline_approved"]
        assert len(baseline_evs) == 5 and all(e["actor"]["id"] == "deployer" for e in baseline_evs)
        assert not any(e["type"] in {"catalog_reviewed", "catalog_second_approval"} for e in events)

        await write_anchor_once(records_client=rec_http, anchor_path=anchor_log)
        export_1 = await rec_store.export_all(viewer_role="auditor")
        cat_1 = await cp_store.backend.select_rows("catalog", order_by="name")
        empty_v: dict[str, Any] = {"calls": [], "cards": {}}

        def _eval(bundle: dict[str, Any], cat: list[dict[str, Any]]) -> dict[str, Any]:
            return evaluate_audit_bundle(
                bundle,
                anchor_path=anchor_log,
                catalog_entries=cat,
                core_receipts=[],
                vendor_reconciliation=empty_v,
            )

        report_1 = _eval(export_1, cat_1)
        assert report_1["passed"] is True
        assert (
            report_1["baseline_approvals_count"] == 5 and report_1["four_eyes_approvals_count"] == 0
        )

        tampered_cat = [
            {**r, "image_digest": "sha256:unreviewed"} if r["name"] == "mail_hold" else dict(r)
            for r in cat_1
        ]
        assert _eval(export_1, tampered_cat)["passed"] is False

        up_v2 = await cp_http.post(
            "/catalog/vendor-cards",
            headers=staff_headers("dana", "risk"),
            json={"card": build_python_signed_vendor_card("2")},
        )
        assert up_v2.status_code == 200 and up_v2.json()["status"] == "pending"
        v2_sha = up_v2.json()["card_sha"]
        v2_scopes = {
            "freeze_card": ["card_token"],
            "replace_card": ["card_token", "mailing_address"],
        }
        await cp_http.post(
            "/catalog/card_services/review",
            headers=staff_headers("dana", "risk"),
            json={"card_sha": v2_sha, "decision": "approve", "data_scopes": v2_scopes},
        )
        sec_v2 = await cp_http.post(
            "/catalog/card_services/second-approval",
            headers=staff_headers("coo", "coo"),
            json={"card_sha": v2_sha, "decision": "approve"},
        )
        assert sec_v2.status_code == 200 and sec_v2.json()["status"] == "approved"

        await write_anchor_once(records_client=rec_http, anchor_path=anchor_log)
        report_2 = _eval(
            await rec_store.export_all(viewer_role="auditor"),
            await cp_store.backend.select_rows("catalog", order_by="name"),
        )
        assert report_2["passed"] is True
        assert (
            report_2["baseline_approvals_count"] == 5 and report_2["four_eyes_approvals_count"] == 1
        )


@pytest.mark.asyncio
async def test_lifespan_closes_client_pools_and_mail_hold_uses_shared_client() -> None:
    """`handle_mail_hold` requires `core_client`, and lifespan closes client pools on shutdown."""
    dates = {"start_date": "2026-06-01", "end_date": "2026-06-10"}
    bad_core: Any = None
    with pytest.raises((TypeError, ValueError, RuntimeError)):
        await handle_mail_hold(
            ServicingPayload(mode="execute", skill="mail_hold", values=dates),
            {"identity_token": issue_identity_token("CUST001", "customer"), "request_id": "req_1"},
            core_client=bad_core,
        )

    mh_app = create_mail_hold_app(
        core_url="http://localhost:8020", records_url="http://localhost:8010"
    )
    async with mh_app.router.lifespan_context(mh_app):
        clients: list[Any] = getattr(mh_app.state, "clients", [])
        assert len(clients) >= 1 and all(not c._client.is_closed for c in clients)
    assert all(c._client.is_closed for c in clients)


@pytest.mark.asyncio
async def test_specialist_a2a_caller_auth_trust_env_and_non_json_staff_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Specialist A2A `POST /` enforces caller keys, `A2AClient` sets `trust_env=False`,
    and `bank.channel` `_forward_staff_proxy` returns structured JSON on non-JSON 502/504.
    """
    from bank.common.clients import A2AClient
    from bank.common.ids import HEADER_AGENT_KEY, HEADER_SERVICE_KEY
    from tests.conftest import a2a_send_rpc

    monkeypatch.setenv("HTTP_PROXY", "http://198.51.100.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://198.51.100.1:9999")
    a2a_client = A2AClient()
    try:
        assert a2a_client._pool._trust_env is False
        assert a2a_client._pool._mounts == {}
    finally:
        await a2a_client.aclose()

    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        mh_client = stack.specialist_clients["mail_hold"]
        rpc = a2a_send_rpc(
            {
                "mode": "prepare",
                "skill": "mail_hold",
                "values": {"start_date": "2026-06-01", "end_date": "2026-06-10"},
            },
            {
                "fs.identity": issue_identity_token("CUST001", "customer"),
                "fs.request_id": "req_a2a_auth",
                "fs.conversation_id": "conv_a2a_auth",
            },
        )
        # Missing caller key -> 401
        r_missing = await mh_client.post("/", headers={"A2A-Version": "1.0"}, json=rpc)
        assert r_missing.status_code == 401
        assert r_missing.json()["code"] == "missing_caller_key"

        # Wrong / sibling specialist key -> 403
        r_wrong = await mh_client.post(
            "/",
            headers={"A2A-Version": "1.0", HEADER_AGENT_KEY: agent_key("open_account")},
            json=rpc,
        )
        assert r_wrong.status_code == 403
        assert r_wrong.json()["code"] == "invalid_caller_key"

        # Authenticated orchestrator caller key -> 200
        r_ok = await mh_client.post(
            "/",
            headers={"A2A-Version": "1.0", HEADER_AGENT_KEY: agent_key("orchestrator")},
            json=rpc,
        )
        assert r_ok.status_code == 200

        # Orchestrator itself rejects missing/non-channel service keys on POST /
        r_orch_missing = await stack.orchestrator_client.post(
            "/", headers={"A2A-Version": "1.0"}, json=rpc
        )
        assert r_orch_missing.status_code == 401
        r_orch_wrong = await stack.orchestrator_client.post(
            "/",
            headers={"A2A-Version": "1.0", HEADER_SERVICE_KEY: load_service_keys()["mail_hold"]},
            json=rpc,
        )
        assert r_orch_wrong.status_code == 403

        # Non-JSON 502/504 upstream errors in staff proxy return structured JSON
        from starlette.responses import PlainTextResponse

        bad_upstream = FastAPI()

        @bad_upstream.get("/queue")
        async def _bad_gateway() -> PlainTextResponse:
            return PlainTextResponse("<html>502 Bad Gateway</html>", status_code=502)

        @bad_upstream.get("/verify")
        async def _gateway_timeout() -> PlainTextResponse:
            return PlainTextResponse("504 Gateway Timeout", status_code=504)

        async with asgi_client(bad_upstream, "http://bad-upstream") as bad_client:
            chan_bad = create_channel_app(
                store=stack.conversation_store,
                orchestrator_http_client=stack.orchestrator_client,
                control_plane_client=bad_client,
                records_client=bad_client,
            )
            async with asgi_client(chan_bad, "http://channel-bad") as chan_c:
                r502 = await chan_c.get(
                    "/proxy/control-plane/queue", headers=staff_headers("priya", "ops")
                )
                assert r502.status_code == 502
                body502 = r502.json()
                assert body502["code"] == "upstream_non_json_502"
                assert "non-JSON" in body502["detail"]

                r504 = await chan_c.get(
                    "/proxy/records/verify", headers=staff_headers("auditor", "auditor")
                )
                assert r504.status_code == 504
                body504 = r504.json()
                assert body504["code"] == "upstream_non_json_504"
                assert "504" in body504["message"]

                # S-7: Staff proxy rejects encoded/dot-segment traversal before upstream dispatch
                for bad_subpath in (
                    "queue/%2e%2e/catalog",
                    "queue/..%2fcatalog",
                    "queue//callback",
                    "queue/%2e/callback",
                ):
                    r_trav = await chan_c.get(
                        f"/proxy/control-plane/{bad_subpath}",
                        headers=staff_headers("priya", "ops"),
                    )
                    assert r_trav.status_code == 403, f"Expected 403 for {bad_subpath}"
