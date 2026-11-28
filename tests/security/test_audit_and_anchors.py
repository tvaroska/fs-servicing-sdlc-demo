"""Audit ledger, hash chains, external anchors, caller binding, and auditor security tests."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from bank.common.canonical import hmac_customer_id
from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient
from bank.common.events import AuditEventCreate
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_SERVICE_KEY, META_CONVERSATION_ID, META_IDENTITY, META_REQUEST_ID
from bank.common.keys import REPO_ROOT, MissingKeyMaterialError, load_service_keys, write_all_keys
from bank.common.servicing import ServicingPayload
from bank.common.store import InMemoryBackend, SqlBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.store import CORE_METADATA
from bank.orchestrator.server import create_orchestrator_app
from bank.records.anchor import append_anchor, verify_anchors_against_events
from bank.records.auditor import evaluate_audit_bundle
from bank.records.chain import sign_event_hash
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.anchor_writer import write_anchor_once
from scripts.auditor_check import _run_against_db_dir, _run_against_http
from scripts.register_agents import apply_baseline_to_store, register_all_via_http
from specialists.address_change.server import create_address_change_app
from specialists.mail_hold.server import create_mail_hold_app
from specialists.open_account.server import create_open_account_app
from tests.conftest import (
    ScriptedLlm,
    a2a_send_rpc,
    asgi_client,
    call_tool_step,
    customer_headers,
    extract_result,
    make_a2a_client,
    make_sync_cp_client,
    running_servicing_stack,
    say_step,
    service_headers,
    specialist_a2a_headers,
    staff_headers,
    wired_model_gateway,
)
from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card


@pytest.mark.asyncio
async def test_cli_tools_succeed_without_web_identity_private_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`register_agents` and `auditor_check` operate without `web_identity.ed25519`."""
    isolated_secrets = tmp_path / "secrets_no_web_priv"
    write_all_keys(isolated_secrets)
    (isolated_secrets / "web_identity.ed25519").unlink()
    monkeypatch.setenv("FS_SECRETS_DIR", str(isolated_secrets))

    vendor_app = FastAPI()

    @vendor_app.get("/reconciliation")
    async def _v_recon() -> dict[str, Any]:
        return {"calls": [], "cards": []}

    async with (
        asgi_client(vendor_app, "http://card-vendor") as v_client,
        running_servicing_stack(
            tmp_path,
            apply_baseline=False,
            vendor_clients={"card_services": v_client},
            with_gateway=False,
            llm=ScriptedLlm([]),
        ) as stack,
    ):
        rows = await register_all_via_http(
            "http://control-plane", apply_baseline=True, client=stack.control_plane_client
        )
        assert len(rows) == 4 and all(r["status"] == "approved" for r in rows)
        await write_anchor_once(
            records_client=stack.records_client, anchor_path=tmp_path / "anchors.log"
        )
        report = await _run_against_http(
            "http://records",
            "http://control-plane",
            "http://core",
            egress_url="http://egress",
            anchor_path=tmp_path / "anchors.log",
            records_client=stack.records_client,
            control_plane_client=stack.control_plane_client,
            core_client=stack.core_client,
            egress_client=stack.egress_client,
        )
        assert report["passed"] is True


@pytest.mark.asyncio
async def test_auditor_catches_unapproved_actions_and_missing_sources(tmp_path: Path) -> None:
    """Auditor catches missing Core/vendor sources and unissued `approval_jti` receipts."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with asgi_client(rec_app, "http://records") as rec_client:
        await write_anchor_once(records_client=rec_client, anchor_path=tmp_path / "anchors.log")
        r_missing_src = await rec_client.get(
            "/auditor-check", headers=staff_headers("auditor", "auditor")
        )
        assert r_missing_src.status_code == 200 and r_missing_src.json()["passed"] is False
    await rec_store.close()

    vendor_app = FastAPI()

    @vendor_app.get("/reconciliation")
    async def _v_recon() -> dict[str, Any]:
        return {"calls": [], "cards": []}

    async with (
        asgi_client(vendor_app, "http://card-vendor") as v_client,
        running_servicing_stack(
            tmp_path / "s2",
            vendor_clients={"card_services": v_client},
            with_gateway=False,
            llm=ScriptedLlm([]),
        ) as stack,
    ):
        await stack.core_store.backend.insert_row(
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
        rec_app2 = create_records_app(
            store=stack.records_store,
            control_plane_client=stack.control_plane_client,
            core_client=stack.core_client,
            egress_client=stack.egress_client,
        )
        async with asgi_client(rec_app2, "http://records2") as rec_client2:
            await rec_client2.post(
                "/events",
                headers=service_headers("control_plane"),
                json={
                    "request_id": "req_unappr",
                    "conversation_id": "conv_unappr",
                    "type": "policy_decided",
                    "data": {
                        "action": "open_account",
                        "required_steps": ["consent"],
                        "stopped": False,
                    },
                },
            )
            await rec_client2.post(
                "/events",
                headers=service_headers("core"),
                json={
                    "request_id": "req_unappr",
                    "conversation_id": "conv_unappr",
                    "type": "receipt",
                    "data": {
                        "receipt_id": "rcpt_unapproved_open",
                        "action": "open_account",
                        "approval_jti": "jti_forged_never_issued",
                    },
                },
            )
            await write_anchor_once(
                records_client=rec_client2, anchor_path=tmp_path / "s2" / "anchors.log"
            )
            audit_resp = await rec_client2.get(
                "/auditor-check", headers=staff_headers("auditor", "auditor")
            )
            report = audit_resp.json()
            assert report["missing_approvals_count"] >= 1 and report["passed"] is False


@pytest.mark.asyncio
async def test_records_binds_actor_signs_all_tables_verifies_anchors_and_pseudonymizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records binds caller, signs all tables, pseudonymizes `CUST*`, and redacts prompts."""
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
    async with asgi_client(rec_app, "http://records") as rec_client:
        ev_resp = await rec_client.post(
            "/events",
            headers=service_headers("control_plane"),
            json={
                "request_id": "req_bind_1",
                "conversation_id": "conv_bind_1",
                "at": "1999-01-01T00:00:00Z",
                "type": "policy_decided",
                "actor": {"kind": "staff", "id": "spoofed_admin"},
                "data": {"customer_id": "CUST001", "action": "mail_hold", "required_steps": []},
            },
        )
        assert ev_resp.status_code == 200
        ev_body = ev_resp.json()
        assert ev_body["actor"] == {"kind": "service", "id": "control_plane"}
        assert not str(ev_body["at"]).startswith("1999-")
        assert "CUST001" not in json.dumps(ev_body)

        outside_payload = {
            "vcall_id": "vcall_1",
            "request_id": "req_bind_1",
            "conversation_id": "conv_bind_1",
            "destination": "card_services",
            "skill": "freeze_card",
            "field_names": ["card_token"],
            "status_code": 200,
        }
        assert (
            await rec_client.post(
                "/outside-calls", headers=service_headers("control_plane"), json=outside_payload
            )
        ).status_code == 403
        assert (
            await rec_client.post(
                "/outside-calls", headers=service_headers("egress"), json=outside_payload
            )
        ).status_code == 200

        assert (
            await rec_client.post(
                "/model-calls",
                headers=service_headers("model_gateway"),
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
        ).status_code == 200

        coo_exp = await rec_client.get("/audit-export", headers=staff_headers("coo", "coo"))
        assert coo_exp.status_code in {200, 403}
        if coo_exp.status_code == 200:
            assert "secret prompt" not in coo_exp.text

        aud_exp = await rec_client.get("/audit-export", headers=staff_headers("auditor", "auditor"))
        assert aud_exp.status_code == 200 and "secret prompt" in aud_exp.text

        two_days_ago = (datetime.now(UTC) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
        with sqlite3.connect(rec_db) as conn:
            conn.execute("UPDATE model_calls SET at = ?", (two_days_ago,))
            conn.commit()
        await rec_client.post(
            "/retention/purge?retention_days=1", headers=service_headers("control_plane")
        )
        assert (await rec_store.backend.select_rows("model_calls"))[0]["purged"] is False

        with sqlite3.connect(rec_db) as conn:
            conn.execute(
                "UPDATE outside_calls SET field_names = ?", (json.dumps(["card_token", "ssn"]),)
            )
            conn.commit()
        assert (await rec_client.get("/verify")).json()["valid"] is False
        assert (await _run_against_db_dir(tmp_path, tmp_path / "anchors.log"))["passed"] is False

    await rec_store.close()
    await cp_backend.close()
    await core_backend.close()

    empty_secrets = tmp_path / "empty_secrets"
    empty_secrets.mkdir()
    monkeypatch.setenv("FS_SECRETS_DIR", str(empty_secrets))
    monkeypatch.delenv("FS_CUSTOMER_HMAC_KEY", raising=False)
    with pytest.raises(MissingKeyMaterialError):
        hmac_customer_id("CUST001")


@pytest.mark.asyncio
async def test_anchors_startup_schedule_24h_freshness_and_auditor_via_egress(
    tmp_path: Path,
) -> None:
    """`write_anchor_once` signs chain head, `/auditor-check` uses egress, and `> 24h` fails."""
    vendor_app = FastAPI()

    @vendor_app.get("/reconciliation")
    async def _v_recon() -> dict[str, Any]:
        return {"calls": [], "cards": {}}

    async with (
        asgi_client(vendor_app, "http://card-vendor") as vendor_http,
        running_servicing_stack(
            tmp_path,
            apply_baseline=False,
            vendor_clients={"card_services": vendor_http},
            with_gateway=False,
            llm=ScriptedLlm([]),
        ) as stack,
    ):
        await apply_baseline_to_store(
            stack.control_plane_store, vendor_card=build_python_signed_vendor_card("1")
        )
        rec_app = create_records_app(
            store=stack.records_store,
            core_client=CoreClient(http_client=stack.core_client, caller_agent="records"),
            control_plane_client=ControlPlaneClient(
                http_client=stack.control_plane_client, caller_service="records"
            ),
            egress_client=EgressClient(http_client=stack.egress_client, caller_agent="records"),
        )
        anchor_file = tmp_path / "anchors.log"
        async with rec_app.router.lifespan_context(rec_app):
            async with asgi_client(rec_app, "http://records") as rec_http:
                await write_anchor_once(records_client=rec_http, anchor_path=anchor_file)
                assert anchor_file.exists()
                check_resp = await rec_http.get(
                    "/auditor-check", headers=staff_headers("auditor1", "auditor")
                )
                assert check_resp.status_code == 200 and check_resp.json()["passed"] is True

    stale_anchor_file = tmp_path / "stale_anchors.log"
    stale_time = (datetime.now(UTC) - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
    append_anchor(
        seq=0,
        head_hash="GENESIS",
        sig=sign_event_hash("GENESIS"),
        at=stale_time,
        anchor_path=stale_anchor_file,
    )
    assert (
        verify_anchors_against_events([], anchor_path=stale_anchor_file)["anchors_valid"] is False
    )


@pytest.mark.asyncio
async def test_records_service_key_revocation_fails_closed_503(tmp_path: Path) -> None:
    """`records` returns HTTP `503` when `/catalog/revoked-keys` lookup fails."""
    broken_cp = FastAPI()

    @broken_cp.get("/catalog/revoked-keys")
    async def _broken_revoked() -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "Control plane DB down"})

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    async with asgi_client(broken_cp, "http://broken-cp") as broken_cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=broken_cp_client)
        async with asgi_client(rec_app, "http://records") as rec_client:
            resp = await rec_client.post(
                "/events",
                headers=service_headers("orchestrator"),
                json=AuditEventCreate(
                    request_id="req_p32",
                    conversation_id="conv_p32",
                    type="request_started",
                    data={"channel": "web"},
                ).model_dump(mode="json"),
            )
            assert resp.status_code == 503
    await rec_store.close()


@pytest.mark.asyncio
async def test_separate_anchor_writer_key_readonly_records_mount_and_no_records_post_anchor(
    tmp_path: Path,
) -> None:
    """Separate `anchor-writer` appends anchors to `:ro` records mount; no `POST /anchor`."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    rec_vols = [str(v) for v in (services["records"].get("volumes") or [])]
    assert any("/app/data/anchors:ro" in v for v in rec_vols)
    assert not any("anchor_writer.ed25519:" in v for v in rec_vols)
    aw_vols = [str(v) for v in (services["anchor-writer"].get("volumes") or [])]
    assert any(v.endswith(":/app/data/anchors") for v in aw_vols)
    assert any("anchor_writer.ed25519:" in v and v.endswith(":ro") for v in aw_vols)

    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA), anchor_path=anchor_file)
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with asgi_client(rec_app, "http://records") as rec_client:
        svc_keys = load_service_keys()
        assert "anchor_writer" in svc_keys
        assert (
            await rec_client.post(
                "/anchor", headers={HEADER_SERVICE_KEY: svc_keys["control_plane"]}
            )
        ).status_code in {404, 405}
        anchor_res = await write_anchor_once(records_client=rec_client, anchor_path=anchor_file)
        assert anchor_res["anchor_sig"]
        v_resp = await rec_client.get("/verify")
        assert v_resp.status_code == 200 and v_resp.json()["anchors_valid"] is True
        assert v_resp.json()["anchors_checked"] == 1
    await rec_store.close()


@pytest.mark.asyncio
async def test_no_swallowed_errors_no_dead_guards_and_specialists_require_inbound_logging(
    tmp_path: Path,
) -> None:
    """Dead `_records_client is None` guards are absent and specialists fail closed on logging."""
    for rel in ("bank/core/store.py", "bank/control_plane/store.py", "bank/common/a2a_server.py"):
        assert "self._records_client is None" not in (REPO_ROOT / rel).read_text(encoding="utf-8")

    prev_rec_url = os.environ.pop("FS_RECORDS_URL", None)
    try:
        with pytest.raises((ValueError, RuntimeError)):
            create_mail_hold_app()
    finally:
        if prev_rec_url is not None:
            os.environ["FS_RECORDS_URL"] = prev_rec_url

    broken_rec = FastAPI()

    @broken_rec.post("/agent-inbound")
    async def _fail_inbound() -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "Ledger write failure"})

    async with (
        running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack,
        asgi_client(broken_rec, "http://broken-records") as broken_rec_client,
    ):
        mh_app = create_mail_hold_app(
            core_client=stack.core_client, records_client=broken_rec_client
        )
        async with asgi_client(mh_app, "http://mail-hold") as mh_client:
            mh_vals = {"start_date": "2026-06-01", "end_date": "2026-06-10"}
            mh_data = ServicingPayload(
                mode="prepare", skill="mail_hold", values=mh_vals
            ).model_dump(mode="json")
            r_mh = await mh_client.post(
                "/",
                headers=specialist_a2a_headers(),
                json=a2a_send_rpc(
                    mh_data,
                    {
                        "fs.identity": issue_identity_token("CUST001", "customer"),
                        "fs.request_id": "req_mh_err",
                        "fs.conversation_id": "conv_mh_err",
                    },
                ),
            )
            state = r_mh.json().get("result", {}).get("task", {}).get("status", {}).get("state")
            assert state == "TASK_STATE_FAILED"


@pytest.mark.asyncio
async def test_dispatcher_a2a_llm_clients_closed_and_no_eager_module_app_globals(
    tmp_path: Path,
) -> None:
    """Lifespan closes `a2a_client` & LLM clients; server modules avoid eager `app = ...`."""
    for rel in (
        "bank/control_plane/server.py",
        "bank/records/server.py",
        "bank/core/server.py",
        "bank/egress/server.py",
        "bank/channel/server.py",
    ):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                assert not any(isinstance(t, ast.Name) and t.id == "app" for t in node.targets)

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with asgi_client(rec_app, "http://records") as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        async with (
            asgi_client(create_control_plane_app(store=cp_store), "http://control-plane") as cp_c,
            wired_model_gateway(rec_client=rec_client, cp_client=cp_c) as gw_client,
        ):
            orch_app = create_orchestrator_app(
                control_plane_client=cp_c, records_client=rec_client, gateway_http_client=gw_client
            )
            ac_app = create_address_change_app(
                records_client=rec_client, gateway_http_client=gw_client
            )
            async with orch_app.router.lifespan_context(orch_app):
                assert not orch_app.state.dispatcher.a2a_client._pool.is_closed
                assert not orch_app.state.executor.agent.model._fs_http_client.is_closed
            assert orch_app.state.dispatcher.a2a_client._pool.is_closed
            assert orch_app.state.executor.agent.model._fs_http_client.is_closed

            async with ac_app.router.lifespan_context(ac_app):
                pass
            for c in ac_app.state.clients:
                if hasattr(c, "_llm"):
                    assert c._llm._fs_http_client.is_closed
        await cp_store.close()
    await rec_store.close()


def test_no_fail_in_hooks_in_production_and_catalog_driven_auditor() -> None:
    """`fail_in_*` test hooks are absent and `auditor.py` routes vendor checks by catalog kind."""
    for rel in (
        "specialists/open_account/graph.py",
        "specialists/open_account/server.py",
        "specialists/close_account/workflow.py",
        "specialists/close_account/server.py",
    ):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                assert not any(a.arg.startswith("fail_in_") for a in all_args)

    base_meta = {"request_id": "req_wv_1", "conversation_id": "conv_wv_1", "trace_id": ""}
    row_sig = {"at": "2026-11-10T01:00:01Z", "row_hash": "r", "sig": "s"}
    ev_row = {
        **base_meta,
        "seq": 1,
        "at": "2026-11-10T01:00:00Z",
        "type": "request_started",
        "actor": {"kind": "customer", "id": "cust_h1"},
        "data": {"channel": "web_form", "skill": "wire_status"},
        "versions": {"policy_hash": "p1"},
        "prev_hash": "0" * 64,
        "hash": "a" * 64,
        "sig": "s",
    }
    oc_row = {
        **base_meta,
        **row_sig,
        "id": 1,
        "source_agent": "orchestrator",
        "destination": "vendor:wire_vendor",
        "vendor_call_id": "vcall_wv_1",
        "field_names": ["wire_ref"],
        "status_code": 200,
    }
    ao_row = {
        **base_meta,
        **row_sig,
        "id": 1,
        "agent": "wire_vendor",
        "task_id": "t1",
        "mode": "prepare",
        "skill": "wire_status",
        "status": "completed",
    }
    bundle = {
        "events": [ev_row],
        "model_calls": [],
        "outside_calls": [oc_row],
        "agent_outbound": [ao_row],
        "agent_inbound": [],
        "notices": [],
    }
    cat_entry = {
        "name": "wire_vendor",
        "kind": "vendor",
        "status": "approved",
        "approved_scopes": {"wire_status": ["wire_ref"]},
    }
    report = evaluate_audit_bundle(
        bundle,
        catalog_entries=[cat_entry],
        core_receipts=[],
        vendor_reconciliation={"calls": [{"vendor_call_id": "vcall_wv_1"}]},
    )
    assert report["logs_agree"] is True


@pytest.mark.asyncio
async def test_sanctions_screens_core_name_stops_on_missing_files_and_hides_reason(
    tmp_path: Path,
) -> None:
    """Sanctions screens Core `full_name`, stops on missing files, and hides reason."""
    oa_vals = {"account_type": "savings", "initial_deposit": "500.00"}
    open_args = {**oa_vals, "applicant_name": "Jane Clean"}
    orch_llm = ScriptedLlm([call_tool_step("open_account", open_args), say_step("Submitted.")])
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=orch_llm) as stack:
        await stack.core_store.backend.update_rows(
            "customers", where={"customer_id": "CUST003"}, values={"full_name": "Viktor Dragunov"}
        )
        oa_bad_app = create_open_account_app(
            core_client=stack.core_client,
            records_client=stack.records_client,
            sanctions_path=tmp_path / "nonexistent_sanctions.yaml",
        )
        async with make_a2a_client(oa_bad_app) as oa_bad_client:
            r_miss = await oa_bad_client.post(
                "/",
                json=a2a_send_rpc(
                    {"mode": "prepare", "skill": "open_account", "values": oa_vals},
                    {
                        META_IDENTITY: issue_identity_token("CUST002", "customer"),
                        META_REQUEST_ID: "req_miss_sanc",
                        META_CONVERSATION_ID: "conv_miss_sanc",
                    },
                ),
            )
            assert extract_result(r_miss.json()).get("status") in {"stopped", "refused"}

        hdrs3 = customer_headers("CUST003")
        cid = (await stack.channel_client.post("/conversations", headers=hdrs3)).json()[
            "conversation_id"
        ]
        msg_resp = await stack.channel_client.post(
            f"/conversations/{cid}/messages",
            headers=hdrs3,
            json={"message": "Open a savings account with $500"},
        )
        body = msg_resp.json()
        assert body["status"] == "stopped"
        assert "sanction" not in str(body.get("response") or "").lower()
        q_resp = await stack.control_plane_client.get(
            "/queue", headers=staff_headers("priya", "ops")
        )
        assert q_resp.status_code == 200 and "sanctions" in q_resp.text.lower()


@pytest.mark.asyncio
async def test_side_table_rows_anchored_and_unanchored_count_reported(tmp_path: Path) -> None:
    """A-4: Side-table counts/digests are anchored and deleting rows or leaving unanchored shows."""
    from bank.records.scorecard_html import render_auditor_html

    rec_db = tmp_path / "records.db"
    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(
        backend=SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{rec_db}"),
        anchor_path=anchor_file,
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with asgi_client(rec_app, "http://records") as rec_client:
        await rec_store.append_event(
            {
                "request_id": "req_a4_1",
                "conversation_id": "conv_a4_1",
                "type": "request_started",
                "data": {"channel": "web"},
            }
        )
        await rec_store.log_outside_call(
            {
                "request_id": "req_a4_1",
                "conversation_id": "conv_a4_1",
                "source_agent": "egress",
                "destination": "usps:address",
                "vendor_call_id": "vcall_a4_1",
                "field_names": ["street"],
                "status_code": 200,
            }
        )
        await rec_store.add_notice(
            {
                "request_id": "req_a4_1",
                "customer_id": "CUST001",
                "channel": "mail",
                "destination": "123 Old St",
                "subject": "Address change alert",
                "body": "Your address was updated.",
            }
        )
        await write_anchor_once(records_client=rec_client, anchor_path=anchor_file)
        export_ok = await rec_store.export_all(viewer_role="auditor")
        rep_ok = evaluate_audit_bundle(
            export_ok,
            anchor_path=anchor_file,
            catalog_entries=[],
            core_receipts=[],
            vendor_reconciliation={"calls": []},
        )
        assert rep_ok["passed"] is True
        assert rep_ok["unanchored_events_count"] == 1
        assert "1 unanchored" in render_auditor_html(rep_ok)

        # Delete anchored outside_calls row -> anchor verification MUST fail.
        with sqlite3.connect(rec_db) as conn:
            conn.execute("DELETE FROM outside_calls WHERE id = 1")
            conn.commit()
        export_del_oc = await rec_store.export_all(viewer_role="auditor")
        rep_del_oc = evaluate_audit_bundle(
            export_del_oc,
            anchor_path=anchor_file,
            catalog_entries=[],
            core_receipts=[],
            vendor_reconciliation={"calls": []},
        )
        assert rep_del_oc["anchors_valid"] is False
        assert rep_del_oc["passed"] is False

        # Delete anchored notices row -> both anchor and cross-log notice check MUST fail.
        with sqlite3.connect(rec_db) as conn:
            conn.execute("DELETE FROM notices WHERE id = 1")
            conn.commit()
        export_del_n = await rec_store.export_all(viewer_role="auditor")
        rep_del_n = evaluate_audit_bundle(
            export_del_n,
            anchor_path=anchor_file,
            catalog_entries=[],
            core_receipts=[],
            vendor_reconciliation={"calls": []},
        )
        assert rep_del_n["logs_agree"] is False
        assert any("missing from notices table" in d for d in rep_del_n["log_discrepancies"])
    await rec_store.close()


@pytest.mark.asyncio
async def test_receipts_per_jti_cap_blocks_repeated_receipts(tmp_path: Path) -> None:
    """A-4: Auditor fails when one approval `jti` is reused across multiple receipts."""
    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA), anchor_path=anchor_file)
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with asgi_client(rec_app, "http://records") as rec_client:
        await rec_store.append_event(
            {
                "request_id": "req_a4_jti",
                "type": "token_issued",
                "data": {"approval_id": "appr_1", "jti": "jti_reused", "action": "address_change"},
            }
        )
        for idx in range(3):
            await rec_store.append_event(
                {
                    "request_id": "req_a4_jti",
                    "type": "receipt",
                    "data": {
                        "receipt_id": f"rcpt_dup_{idx}",
                        "action": "address_change",
                        "approval_jti": "jti_reused",
                    },
                }
            )
        await write_anchor_once(records_client=rec_client, anchor_path=anchor_file)
        export_data = await rec_store.export_all(viewer_role="auditor")
        report = evaluate_audit_bundle(
            export_data,
            anchor_path=anchor_file,
            catalog_entries=[],
            core_receipts=[],
            vendor_reconciliation={"calls": []},
        )
        assert report["passed"] is False
        assert report["missing_approvals_count"] >= 1
        assert any("jti_reused" in msg for msg in report["missing_approvals"])
    await rec_store.close()


@pytest.mark.asyncio
async def test_receipt_event_retry_outbox_recovers_after_records_outage(tmp_path: Path) -> None:
    """A-4: Core transactional outbox re-emits lost notice and receipt event on idempotent retry."""
    from bank.common.approval import issue_approval_token
    from bank.common.clients import ServiceClientError
    from bank.common.ids import (
        HEADER_AGENT_KEY,
        HEADER_APPROVAL,
        HEADER_IDEMPOTENCY_STEP,
        HEADER_REQUEST_ID,
    )
    from bank.core.store import CoreStore
    from tests.conftest import agent_key

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    real_rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    fail_records = {"enabled": True}

    async def _flaky_records_asgi(scope: Any, receive: Any, send: Any) -> None:
        if (
            fail_records["enabled"]
            and scope.get("type") == "http"
            and scope.get("method") == "POST"
            and str(scope.get("path") or "") in {"/notices", "/events"}
        ):
            await JSONResponse(status_code=503, content={"detail": "records outage"})(
                scope, receive, send
            )
            return
        await real_rec_app(scope, receive, send)

    async with asgi_client(_flaky_records_asgi, "http://records") as flaky_rec:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=flaky_rec
        )
        await cp_store.initialize()
        async with asgi_client(create_control_plane_app(store=cp_store), "http://cp") as cp_http:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=flaky_rec,
                control_plane_client=cp_http,
            )
            await core_store.initialize(seed=True)
            from bank.core.server import create_core_app

            async with asgi_client(create_core_app(store=core_store), "http://core") as core_http:
                vals = {
                    "street": "742 Evergreen Ter",
                    "city": "Springfield",
                    "state": "IL",
                    "zip_code": "62704",
                    "replace_mailing": False,
                }
                tok = issue_approval_token(
                    aud="address_change",
                    sub="CUST001",
                    act="address_change",
                    values=vals,
                    steps=[
                        {"type": "consent", "at": "2026-11-28T00:00:00Z"},
                        {"type": "otp", "at": "2026-11-28T00:00:01Z"},
                    ],
                    policy_hash="pol_outbox",
                    request_id="req_outbox_1",
                    jti="jti_outbox_1",
                )
                hdrs = {
                    **customer_headers("CUST001"),
                    HEADER_AGENT_KEY: agent_key("address_change"),
                    HEADER_APPROVAL: tok,
                    HEADER_IDEMPOTENCY_STEP: "address_change",
                    HEADER_REQUEST_ID: "req_outbox_1",
                }

                # First attempt commits Core address + outbox rows, then fails flushing to Records.
                with pytest.raises(ServiceClientError):
                    await core_http.post("/customers/CUST001/address", headers=hdrs, json=vals)
                pending = await core_store.backend.select_rows(
                    "outbox_events", where={"delivered_at": None}
                )
                assert len(pending) == 2

                # Records recovers -> idempotent retry flushes both notice & receipt event once.
                fail_records["enabled"] = False
                r_retry = await core_http.post(
                    "/customers/CUST001/address", headers=hdrs, json=vals
                )
                assert r_retry.status_code == 200
                assert (
                    await core_store.backend.select_rows(
                        "outbox_events", where={"delivered_at": None}
                    )
                    == []
                )
                notices = await rec_store.list_notices(customer_id="CUST001")
                assert len(notices) == 1
                tl = await rec_store.get_request_timeline("req_outbox_1", viewer_role="auditor")
                assert sum(1 for e in tl["events"] if e["type"] == "receipt") == 1

                # Third retry does not duplicate notice or receipt event.
                r_retry2 = await core_http.post(
                    "/customers/CUST001/address", headers=hdrs, json=vals
                )
                assert r_retry2.status_code == 200
                assert len(await rec_store.list_notices(customer_id="CUST001")) == 1
                tl2 = await rec_store.get_request_timeline("req_outbox_1", viewer_role="auditor")
                assert sum(1 for e in tl2["events"] if e["type"] == "receipt") == 1
            await core_store.close()
        await cp_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_forged_signature_and_rewritten_chain_and_forged_anchor_rejected(
    tmp_path: Path,
) -> None:
    """T-4 (`chain.py:246`, `anchor.py:138,154`): Reject bad sig, rewritten chain, bad anchor."""
    from bank.records.chain import compute_event_hash, verify_event_chain

    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA), anchor_path=anchor_file)
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with asgi_client(rec_app, "http://records") as rec_client:
        ev = await rec_store.append_event(
            {
                "request_id": "req_t4_chain",
                "type": "request_started",
                "data": {"channel": "web"},
            }
        )
        await write_anchor_once(records_client=rec_client, anchor_path=anchor_file)

        # 1. Valid hash/prev_hash/seq with forged Ed25519 signature (`chain.py:246`).
        forged_ev = {**ev, "sig": "A" * 86}
        chain_chk = verify_event_chain([forged_ev])
        assert chain_chk["valid"] is False
        assert any("Ed25519 signature" in err for err in chain_chk["errors"])

        # 2. Re-signed rewritten chain against old valid anchor (`anchor.py:154`).
        rewritten = {**ev, "data": {"channel": "tampered_rewritten"}}
        rewritten["hash"] = compute_event_hash(rewritten)
        rewritten["sig"] = sign_event_hash(rewritten["hash"])
        assert verify_event_chain([rewritten])["valid"] is True
        res_rewritten = verify_anchors_against_events([rewritten], anchor_path=anchor_file)
        assert res_rewritten["anchors_valid"] is False
        assert "Anchor mismatch" in str(res_rewritten["error"])

        # 3. Forged anchor_writer signature (`anchor.py:138`).
        forged_anchor_file = tmp_path / "forged_anchors.log"
        orig_line = json.loads(anchor_file.read_text(encoding="utf-8").strip())
        orig_line["anchor_sig"] = "B" * 86
        forged_anchor_file.write_text(json.dumps(orig_line) + "\n", encoding="utf-8")
        res_forged_anchor = verify_anchors_against_events([ev], anchor_path=forged_anchor_file)
        assert res_forged_anchor["anchors_valid"] is False
        assert "anchor_writer Ed25519" in str(res_forged_anchor["error"])
    await rec_store.close()
