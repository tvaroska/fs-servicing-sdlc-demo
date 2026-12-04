"""Unit tests for `bank.records`: hash chain, Ed25519 signatures, anchors, roles (§3.1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.routing import APIRoute

from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore


def _svc_headers(service_name: str = "orchestrator") -> dict[str, str]:
    return {HEADER_SERVICE_KEY: load_service_keys()[service_name]}


@pytest.fixture(params=["memory", "sqlite"])
async def records_env(request: pytest.FixtureRequest, tmp_path: Path):
    anchor_file = tmp_path / "anchors" / "anchors.log"
    backend: StorageBackend
    if request.param == "memory":
        backend = InMemoryBackend(RECORDS_METADATA)
    else:
        db_file = tmp_path / "records.db"
        backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{db_file}")

    store = RecordsStore(backend=backend, anchor_path=anchor_file)
    await store.initialize()
    from tests.conftest import make_asgi_cp_client

    cp_store, cp_client = await make_asgi_cp_client()
    app = create_records_app(store=store, anchor_path=anchor_file, control_plane_client=cp_client)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://records") as client:
        yield {"store": store, "client": client, "app": app, "anchor_file": anchor_file}
    await cp_client.aclose()
    await cp_store.close()
    await store.close()


def test_records_has_zero_update_or_delete_routes() -> None:
    """Build Plan §3.1: A route-table test proves there are no update or delete endpoints."""
    app = create_records_app(control_plane_url="http://localhost:8000")
    forbidden_methods = {"PUT", "PATCH", "DELETE"}
    for route in app.routes:
        if isinstance(route, APIRoute):
            overlap = forbidden_methods.intersection(route.methods or set())
            assert not overlap, f"Forbidden mutating HTTP method {overlap} on route {route.path}"


@pytest.mark.asyncio
async def test_records_chain_verify_and_tamper_detection(records_env: dict) -> None:
    client: httpx.AsyncClient = records_env["client"]
    store: RecordsStore = records_env["store"]
    cust_tok = issue_identity_token("CUST001", "customer")

    r1 = await client.post(
        "/events",
        headers={**_svc_headers("orchestrator"), HEADER_IDENTITY: cust_tok},
        json={
            "request_id": "req_101",
            "conversation_id": "conv_101",
            "type": "request_started",
            "actor": {"kind": "customer", "id": "CUST001"},
            "data": {"channel": "web"},
        },
    )
    assert r1.status_code == 200
    ev1 = r1.json()
    assert ev1["seq"] == 1
    assert ev1["prev_hash"] == "0" * 64

    r2 = await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_101",
            "conversation_id": "conv_101",
            "type": "plan_made",
            "actor": {"kind": "service", "id": "orchestrator"},
            "data": {"actions": ["address_change", "mail_hold", "close_account"]},
        },
    )
    assert r2.status_code == 200
    ev2 = r2.json()
    assert ev2["seq"] == 2
    assert ev2["prev_hash"] == ev1["hash"]

    verify_ok = (await client.get("/verify")).json()
    assert verify_ok["valid"] is True
    assert verify_ok["event_count"] == 2

    # Write anchor via dedicated anchor writer
    from scripts.anchor_writer import write_anchor_once

    anchor_entry = await write_anchor_once(
        records_client=client, anchor_path=records_env["anchor_file"]
    )
    assert anchor_entry["seq"] == 2

    verify_with_anchor = (await client.get("/verify")).json()
    assert verify_with_anchor["valid"] is True
    assert verify_with_anchor["anchors_checked"] == 1

    # Tamper with row 1 data in the underlying storage backend -> verify must fail
    await store.backend.update_rows(
        "events",
        where={"seq": 1},
        values={"data": {"channel": "tampered"}},
    )
    verify_tampered = (await client.get("/verify")).json()
    assert verify_tampered["valid"] is False
    assert any("hash mismatch" in err for err in verify_tampered["errors"])


@pytest.mark.asyncio
async def test_records_rewritten_chain_fails_against_anchor(records_env: dict) -> None:
    from scripts.anchor_writer import write_anchor_once

    client: httpx.AsyncClient = records_env["client"]
    store: RecordsStore = records_env["store"]

    await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_201",
            "type": "request_started",
            "data": {"step": 1},
        },
    )
    await write_anchor_once(records_client=client, anchor_path=records_env["anchor_file"])

    # Simulate an attacker deleting all rows in DB to rewrite the chain from scratch
    await store.backend.delete_rows("events", where={"seq": 1})
    await store.backend.delete_rows("events", where={"seq": 2})

    verify_after_wipe = (await client.get("/verify")).json()
    assert verify_after_wipe["valid"] is False
    assert verify_after_wipe["anchors_valid"] is False
    assert any("missing from events table" in err for err in verify_after_wipe["anchor_errors"])


@pytest.mark.asyncio
async def test_records_rejects_free_text_and_enforces_role_visibility(records_env: dict) -> None:
    client: httpx.AsyncClient = records_env["client"]

    # Customer free text in event.data must be rejected
    bad_ev = await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_301",
            "type": "request_started",
            "data": {"free_text": "My secret message"},
        },
    )
    assert bad_ev.status_code == 400

    # Log a request_started event, an approval_requested event, and a model call with prompts
    await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_301",
            "type": "request_started",
            "data": {"channel": "web"},
        },
    )
    await client.post(
        "/events",
        headers=_svc_headers("control_plane"),
        json={
            "request_id": "req_301",
            "type": "approval_requested",
            "data": {"approval_id": "appr_1"},
        },
    )
    await client.post(
        "/model-calls",
        headers=_svc_headers("model_gateway"),
        json={
            "request_id": "req_301",
            "conversation_id": "conv_301",
            "agent": "orchestrator",
            "model_alias": "fs-default",
            "model_upstream": "scripted",
            "prompt_messages": [{"role": "user", "content": "Close checking ending 1001"}],
            "response_text": "Calling close_account",
            "tool_calls": ["close_account"],
            "status": "success",
        },
    )

    risk_token = issue_identity_token("dana", "risk")
    ops_token = issue_identity_token("priya", "ops")
    cust_token = issue_identity_token("CUST001", "customer")

    # Risk sees all events and full prompts
    risk_tl = (await client.get("/requests/req_301", headers={HEADER_IDENTITY: risk_token})).json()
    assert len(risk_tl["events"]) == 2
    assert risk_tl["model_calls"][0]["prompt_messages"] is not None

    # Ops sees only queue-related events and has prompts redacted
    ops_tl = (await client.get("/requests/req_301", headers={HEADER_IDENTITY: ops_token})).json()
    assert [e["type"] for e in ops_tl["events"]] == ["approval_requested"]
    assert ops_tl["model_calls"][0]["prompt_messages"] is None
    assert ops_tl["model_calls"][0]["response_text"] is None

    # Customer cannot read staff audit timelines
    cust_resp = await client.get("/requests/req_301", headers={HEADER_IDENTITY: cust_token})
    assert cust_resp.status_code == 403


@pytest.mark.asyncio
async def test_records_retention_purge_redacts_old_prompts(records_env: dict) -> None:
    client: httpx.AsyncClient = records_env["client"]
    store: RecordsStore = records_env["store"]
    old_date = (datetime.now(UTC) - timedelta(days=95)).isoformat().replace("+00:00", "Z")

    await client.post(
        "/model-calls",
        headers=_svc_headers("model_gateway"),
        json={
            "request_id": "req_old",
            "conversation_id": "conv_old",
            "agent": "orchestrator",
            "prompt_messages": [{"role": "user", "content": "old prompt"}],
            "response_text": "old reply",
            "tool_calls": [],
        },
    )
    # Age req_old past the fixed 90-day retention horizon
    await store.backend.update_rows(
        "model_calls",
        where={"request_id": "req_old"},
        values={"at": old_date},
    )
    await client.post(
        "/model-calls",
        headers=_svc_headers("model_gateway"),
        json={
            "request_id": "req_new",
            "conversation_id": "conv_new",
            "agent": "orchestrator",
            "prompt_messages": [{"role": "user", "content": "recent prompt"}],
            "response_text": "recent reply",
            "tool_calls": [],
        },
    )

    purge_resp = await client.post("/retention/purge", headers=_svc_headers("control_plane"))
    assert purge_resp.status_code == 200
    assert purge_resp.json()["purged_model_calls"] == 1

    auditor_token = issue_identity_token("auditor", "auditor")
    old_tl = (
        await client.get("/requests/req_old", headers={HEADER_IDENTITY: auditor_token})
    ).json()
    assert old_tl["model_calls"][0]["prompt_messages"] is None
    assert old_tl["model_calls"][0]["purged"] is True

    new_tl = (
        await client.get("/requests/req_new", headers={HEADER_IDENTITY: auditor_token})
    ).json()
    assert new_tl["model_calls"][0]["prompt_messages"] is not None
    assert new_tl["model_calls"][0]["purged"] is False

    # A subsequent 0-LLM request must keep model_upstream='none' (no cross-request leak)
    zero_llm_resp = await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_zero_llm_form",
            "conversation_id": "conv_zero_llm_form",
            "type": "request_started",
            "data": {"mode": "form"},
        },
    )
    assert zero_llm_resp.status_code == 200
    assert zero_llm_resp.json()["versions"]["model_upstream"] == "none"


def test_records_refuses_startup_without_control_plane_client_or_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Records refuses startup without `control_plane_client` or `FS_CONTROL_PLANE_URL`."""
    monkeypatch.delenv("FS_CONTROL_PLANE_URL", raising=False)
    store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA))
    with pytest.raises(RuntimeError, match=r"FS_CONTROL_PLANE_URL|control_plane_client"):
        create_records_app(store=store)


def test_vendor_credential_only_in_egress_and_card_vendor_and_no_direct_vendor_fallback(
    tmp_path: Path,
) -> None:
    """Only `egress` and `card_vendor` bundles hold `card_vendor_credential`; direct vendor
    reconciliation fallbacks are absent from `bank.records.server` and `scripts.auditor_check`.
    """
    import inspect

    import yaml

    import bank.records.server as rec_server_mod
    import scripts.auditor_check as auditor_cli_mod
    from bank.common.keys import write_all_keys

    sec_dir = tmp_path / "secrets_check"
    write_all_keys(sec_dir)
    holders: set[str] = set()
    for bundle_file in (sec_dir / "services").glob("*.yaml"):
        parsed = yaml.safe_load(bundle_file.read_text(encoding="utf-8")) or {}
        if "card_vendor_credential" in parsed:
            holders.add(bundle_file.stem)
    assert holders == {"egress", "card_vendor"}

    assert not hasattr(rec_server_mod, "_VendorReconciliationClient")
    rec_params = set(inspect.signature(create_records_app).parameters)
    assert "vendor_client" not in rec_params
    assert "vendor_url" not in rec_params

    cli_params = set(inspect.signature(auditor_cli_mod._run_against_http).parameters)
    assert "vendor_client" not in cli_params
    assert "vendor_url" not in cli_params


@pytest.mark.asyncio
async def test_egress_only_reconciliation_iterates_all_approved_vendors(tmp_path: Path) -> None:
    """Records `/auditor-check` and `auditor_check` iterate every approved `kind == 'vendor'`
    catalog entry through `egress` rather than hard-coding `card_services`.
    """
    from fastapi import FastAPI

    from bank.control_plane.server import create_control_plane_app
    from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
    from bank.core.server import create_core_app
    from bank.core.store import CORE_METADATA, CoreStore
    from bank.egress.server import create_egress_app
    from scripts.anchor_writer import write_anchor_once
    from scripts.auditor_check import _run_against_http

    queried_vendors: list[str] = []

    def _make_vendor_app(vname: str, vcall_id: str) -> FastAPI:
        vapp = FastAPI()

        @vapp.get("/reconciliation")
        async def _recon() -> dict[str, list[dict[str, str]]]:
            queried_vendors.append(vname)
            return {"calls": [{"vendor_call_id": vcall_id}], "cards": []}

        return vapp

    egress_cfg = tmp_path / "egress_multi.yaml"
    egress_cfg.write_text(
        "version: 1\n"
        "sources:\n"
        "  records:\n"
        "    allowed_destinations:\n"
        "      vendor:card_services: [reconciliation]\n"
        "      vendor:wire_services: [reconciliation]\n"
        "  auditor:\n"
        "    allowed_destinations:\n"
        "      vendor:card_services: [reconciliation]\n"
        "      vendor:wire_services: [reconciliation]\n",
        encoding="utf-8",
    )

    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA), anchor_path=anchor_file)
    await rec_store.initialize()

    cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await cp_store.backend.initialize()
    for vname, skill_name, scope_field in (
        ("card_services", "freeze_card", "card_token"),
        ("wire_services", "freeze_card", "card_token"),
    ):
        await cp_store.backend.insert_row(
            "catalog",
            {
                "name": vname,
                "kind": "vendor",
                "status": "approved",
                "card": {"name": vname, "version": "1.0.0"},
                "card_sha": f"sha_{vname}",
                "image_digest": "vendor:1.0.0",
                "approved_scopes": {skill_name: [scope_field]},
                "broad_personal_data": False,
                "reviewed_by": "deployer",
                "second_approved_by": None,
                "send_back_reason": None,
                "updated_at": "2026-11-10T00:00:00Z",
            },
        )

    cp_app = create_control_plane_app(store=cp_store)
    v1_app = _make_vendor_app("card_services", "vcall_cs_1")
    v2_app = _make_vendor_app("wire_services", "vcall_ws_1")

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=v1_app), base_url="http://card-vendor"
        ) as v1_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=v2_app), base_url="http://wire-vendor"
        ) as v2_client,
    ):
        boot_rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=boot_rec_app), base_url="http://records"
        ) as boot_rec_client:
            cp_store.records_client = boot_rec_client
            await cp_store.initialize()

            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=boot_rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                egress_app = create_egress_app(
                    control_plane_client=cp_client,
                    records_client=boot_rec_client,
                    core_client=core_client,
                    vendor_clients={"card_services": v1_client, "wire_services": v2_client},
                    config_path=egress_cfg,
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
                ) as egress_client:
                    rec_app = create_records_app(
                        store=rec_store,
                        control_plane_client=cp_client,
                        core_client=core_client,
                        egress_client=egress_client,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
                    ) as rec_client:
                        # Seed matching outside_calls for card_services ONLY -> wire_services call
                        # `vcall_ws_1` will be caught as missing ONLY if wire_services was queried!
                        await rec_client.post(
                            "/events",
                            headers=_svc_headers("orchestrator"),
                            json={
                                "request_id": "req_mv_1",
                                "type": "request_started",
                                "data": {"channel": "web"},
                            },
                        )
                        await rec_client.post(
                            "/outside-calls",
                            headers=_svc_headers("egress"),
                            json={
                                "request_id": "req_mv_1",
                                "conversation_id": "conv_mv_1",
                                "source_agent": "orchestrator",
                                "destination": "vendor:card_services",
                                "vendor_call_id": "vcall_cs_1",
                                "field_names": ["card_token"],
                                "status_code": 200,
                            },
                        )
                        await write_anchor_once(records_client=rec_client, anchor_path=anchor_file)

                        auditor_tok = issue_identity_token("auditor", "auditor")
                        r_http = await rec_client.get(
                            "/auditor-check", headers={HEADER_IDENTITY: auditor_tok}
                        )
                        assert r_http.status_code == 200
                        rep_http = r_http.json()
                        assert "wire_services" in queried_vendors
                        assert rep_http["logs_agree"] is False
                        assert any("vcall_ws_1" in d for d in rep_http["log_discrepancies"])

                        queried_vendors.clear()
                        rep_cli = await _run_against_http(
                            "http://records",
                            "http://control-plane",
                            "http://core",
                            egress_url="http://egress",
                            anchor_path=anchor_file,
                            records_client=rec_client,
                            control_plane_client=cp_client,
                            core_client=core_client,
                            egress_client=egress_client,
                        )
                        assert "wire_services" in queried_vendors
                        assert rep_cli["logs_agree"] is False
                        assert any("vcall_ws_1" in d for d in rep_cli["log_discrepancies"])

                await core_store.close()
        await cp_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_policy_hash_stamp_detail_pseudonym_and_unknown_vendor_refused(
    tmp_path: Path,
) -> None:
    """A-6: Stamp sent/live policy_hash, pseudonymize CUST* in detail, fail unknown vendors."""
    from bank.records.auditor import evaluate_audit_bundle
    from scripts.anchor_writer import write_anchor_once

    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA), anchor_path=anchor_file)
    await rec_store.initialize()

    custom_hash = "sha256:custom_policy_v99"
    ev = await rec_store.append_event(
        {
            "request_id": "req_a6_1",
            "conversation_id": "conv_a6_1",
            "type": "blocked_attempt",
            "data": {
                "reason": "invalid_approval_token",
                "customer_id": "CUST001",
                "detail": "Approval token subject mismatch: token sub='CUST001' != 'CUST002'",
            },
            "versions": {"policy_hash": custom_hash},
        },
        caller_service="control_plane",
    )
    assert ev["versions"]["policy_hash"] == custom_hash

    forged_ev = await rec_store.append_event(
        {
            "request_id": "req_a6_2",
            "conversation_id": "conv_a6_2",
            "type": "blocked_attempt",
            "data": {"reason": "spoof_attempt"},
            "versions": {"policy_hash": "sha256:forged_by_orch"},
        },
        caller_service="orchestrator",
    )
    assert forged_ev["versions"]["policy_hash"] != "sha256:forged_by_orch"
    detail_text = str(ev["data"]["detail"])
    assert "CUST001" not in detail_text
    assert "CUST002" not in detail_text
    assert detail_text.count("cust_hmac_") == 2

    # Uncatalogued vendor destination MUST fail auditor egress check (never default-allow).
    await rec_store.log_outside_call(
        {
            "request_id": "req_a6_1",
            "conversation_id": "conv_a6_1",
            "source_agent": "orchestrator",
            "destination": "vendor:rogue_exfil",
            "vendor_call_id": "vcall_rogue_1",
            "field_names": ["card_token"],
            "status_code": 200,
        }
    )
    from bank.control_plane.server import create_control_plane_app
    from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore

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
            await write_anchor_once(records_client=rec_client, anchor_path=anchor_file)
    export = await rec_store.export_all(viewer_role="auditor")
    rep = evaluate_audit_bundle(
        export,
        anchor_path=anchor_file,
        catalog_entries=[],
        core_receipts=[],
        vendor_reconciliation={"calls": [], "cards": {}},
    )
    assert rep["passed"] is False
    assert any("uncatalogued vendor destination" in c for c in rep["overshared_calls"])
    await cp_store.close()
    await rec_store.close()


def test_compliance_bundle_sign_verify_and_tamper_detection(tmp_path: Path) -> None:
    """Detached Ed25519 compliance bundle verifies offline and rejects tampering/wrong keys."""
    import json
    from decimal import Decimal

    from bank.common.canonical import sha256_canonical
    from bank.common.keys import load_public_key_pem
    from bank.records import bundle as bundle_mod

    sample = {"passed": True, "compliance_rate": 1.0, "total_events": 4, "limit": Decimal("25.00")}
    bundle_path = tmp_path / "out" / "compliance_bundle.json"
    written_bundle, written_sig = bundle_mod.write_signed_compliance_bundle(
        bundle_path, sample, source={"mode": "db_dir"}
    )
    assert written_bundle.is_file() and written_sig == Path(f"{bundle_path}.sig")
    assert written_sig == bundle_mod.default_signature_path(bundle_path)
    ok = bundle_mod.verify_compliance_bundle(bundle_path)
    assert ok["valid"] is True and ok["report_passed"] is True and ok["signer"] == "deployer"
    bundle_obj = json.loads(bundle_path.read_text(encoding="utf-8"))
    sig_obj = json.loads(written_sig.read_text(encoding="utf-8"))
    assert bundle_obj["report"]["limit"] == "25.00"

    tampered = {**bundle_obj, "report": {**bundle_obj["report"], "total_events": 99}}
    assert bundle_mod.verify_compliance_bundle_data(tampered, sig_obj)["valid"] is False
    forged = {**sig_obj, "payload_sha256": sha256_canonical(tampered)}
    assert bundle_mod.verify_compliance_bundle_data(tampered, forged)["valid"] is False
    bad_sig = {**sig_obj, "signature": "A" * 86}
    assert bundle_mod.verify_compliance_bundle_data(bundle_obj, bad_sig)["valid"] is False
    wrong = bundle_mod.verify_compliance_bundle(
        bundle_path, public_key_pem=load_public_key_pem("web_identity")
    )
    assert wrong["valid"] is False
    bad = bundle_mod.verify_compliance_bundle_data(
        {**bundle_obj, "signer": "../x"}, {**sig_obj, "key_name": "../x"}
    )
    assert bad["valid"] is False
    written_sig.unlink()
    assert bundle_mod.verify_compliance_bundle(bundle_path)["valid"] is False


@pytest.mark.asyncio
async def test_auditor_check_cli_bundle_out_and_verify_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`auditor_check --bundle-out` emits verifiable bundle alongside `--json`/`--html`."""
    import json

    from scripts.auditor_check import main_async

    async def _fake_db(db_dir: Path, anchor_path: Path | None) -> dict[str, object]:
        del db_dir, anchor_path
        return {"passed": True, "compliance_rate": 1.0, "total_events": 2, "chain_valid": True}

    monkeypatch.setattr("scripts.auditor_check._run_against_db_dir", _fake_db)
    html_out, bundle_out = tmp_path / "scorecard.html", tmp_path / "audit_bundle.json"
    cli_args = [
        "--db-dir", str(tmp_path), "--json", "--html", str(html_out),
        "--bundle-out", str(bundle_out),
    ]
    assert await main_async(cli_args) == 0 and json.loads(capsys.readouterr().out)["passed"] is True
    assert html_out.is_file() and bundle_out.is_file()
    assert (tmp_path / "audit_bundle.json.sig").is_file()
    assert await main_async(["--verify-bundle", str(bundle_out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    data = json.loads(bundle_out.read_text(encoding="utf-8"))
    data["report"]["passed"] = False
    bundle_out.write_text(json.dumps(data), encoding="utf-8")
    assert await main_async(["--verify-bundle", str(bundle_out)]) == 1
    assert "INVALID" in capsys.readouterr().out
