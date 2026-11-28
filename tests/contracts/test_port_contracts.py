"""Port, adapter, live TypeScript vendor, and frozen wire-contract tests (`@pytest.mark.port`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from bank.common.address import FixtureVerifier
from bank.common.approval import issue_approval_token
from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient, RecordsClient
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_EGRESS_KEY, META_APPROVAL
from bank.common.keys import REPO_ROOT, load_egress_keys, load_public_key_pem
from bank.common.servicing import (
    agent_card_to_dict,
    dict_to_agent_card,
    verify_agent_card_signature,
)
from bank.common.store import InMemoryBackend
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
from bank.records.auditor import USPS_ALLOWED_FIELDS
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.export_specs import SPECS_DIR, collect_a2a_card_specs, collect_openapi_specs
from specialists.address_change.address_check import UspsVerifier
from specialists.mail_hold.server import create_mail_hold_app
from tests.conftest import (
    a2a_send_rpc,
    asgi_client,
    free_local_port,
    specialist_a2a_headers,
)
from tests.contracts.test_card_vendor_contract import TSX_CLI, VENDOR_DIR


@pytest.mark.port
@pytest.mark.asyncio
async def test_usps_verifier_and_fixture_verifier_port_parity_through_egress(
    tmp_path: Path,
) -> None:
    """`UspsVerifier` routes through `bank.egress` with full parity against `FixtureVerifier`."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with asgi_client(cp_app, "http://control-plane") as cp_http:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_http)
        async with asgi_client(rec_app, "http://records") as rec_http:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_http,
                control_plane_client=cp_http,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)
            async with asgi_client(core_app, "http://core") as core_http:
                egress_app = create_egress_app(
                    control_plane_client=ControlPlaneClient(
                        http_client=cp_http, caller_service="egress"
                    ),
                    records_client=RecordsClient(http_client=rec_http, caller_service="egress"),
                    core_client=CoreClient(http_client=core_http, caller_agent="egress"),
                )
                async with asgi_client(egress_app, "http://egress") as egress_http:
                    # Direct unauthenticated egress lookup is refused (403)
                    unauth = await egress_http.get(
                        "/usps/address",
                        params={"streetAddress": "742 Evrgreen Ter", "ZIPCode": "62704"},
                    )
                    assert unauth.status_code == 403

                    # Wrong key is also refused (403)
                    bad_key = await egress_http.get(
                        "/usps/address",
                        headers={HEADER_EGRESS_KEY: "not-a-real-egress-key"},
                        params={"streetAddress": "742 Evrgreen Ter", "ZIPCode": "62704"},
                    )
                    assert bad_key.status_code == 403

                    fixture_verifier = FixtureVerifier()
                    usps_verifier = UspsVerifier(
                        egress_client=EgressClient(
                            http_client=egress_http, caller_agent="address_change"
                        )
                    )

                    # Parity case 1: typo standardization
                    fix_ok = await fixture_verifier.verify(
                        street="742 Evrgreen Ter",
                        city="Springfeld",
                        state="IL",
                        zip_code="62704",
                    )
                    egress_ok = await usps_verifier.verify(
                        street="742 Evrgreen Ter",
                        city="Springfeld",
                        state="IL",
                        zip_code="62704",
                        request_id="req_port_usps_1",
                        conversation_id="conv_port_usps_1",
                    )
                    assert egress_ok.valid is fix_ok.valid is True
                    assert egress_ok.street == fix_ok.street == "742 Evergreen Ter"
                    assert egress_ok.city == fix_ok.city == "Springfield"
                    assert egress_ok.state == fix_ok.state == "IL"
                    assert egress_ok.zip_code == fix_ok.zip_code == "62704"
                    assert egress_ok.corrected is fix_ok.corrected is True
                    assert egress_ok.vendor_call_id is not None
                    assert egress_ok.vendor_call_id.startswith("vcall_")

                    # Parity case 2: blank street refused locally by both; street-only refused by
                    # UspsVerifier without issuing an outbound egress call
                    outside_before = len(await rec_store.backend.select_rows("outside_calls"))
                    fix_blank = await fixture_verifier.verify(street="")
                    egress_blank = await usps_verifier.verify(street="")
                    egress_street_only = await usps_verifier.verify(street="742 Evergreen Ter")
                    assert fix_blank.valid is False
                    assert egress_blank.valid is False
                    assert egress_street_only.valid is False
                    outside_after = await rec_store.backend.select_rows("outside_calls")
                    assert len(outside_after) == outside_before == 1
                    row = outside_after[0]
                    assert row["destination"] == "usps:address"
                    assert row["request_id"] == "req_port_usps_1"
                    assert set(row["field_names"]).issubset(USPS_ALLOWED_FIELDS)

            await core_store.close()
    await cp_store.close()
    await rec_store.close()


@pytest.mark.port
@pytest.mark.asyncio
async def test_live_typescript_card_vendor_through_egress_matches_python_contract(
    tmp_path: Path,
) -> None:
    """Run the live TypeScript `vendor/card_services` server behind `bank.egress` and verify."""
    node_bin = shutil.which("node")
    if node_bin is None or not TSX_CLI.is_file():
        pytest.skip("node or vendor/card_services/node_modules missing")

    port = free_local_port()
    vendor_url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PORT": str(port),
        "CARD_AGENT_VERSION": "2",
    }

    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [node_bin, str(TSX_CLI), str(VENDOR_DIR / "src" / "server.ts")],
            cwd=str(VENDOR_DIR),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 15.0
            healthy = False
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as probe:
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        log_fh.seek(0)
                        pytest.fail(f"TypeScript card-vendor exited early:\n{log_fh.read()}")
                    with contextlib.suppress(httpx.HTTPError):
                        r = await probe.get(f"{vendor_url}/health")
                        if r.status_code == 200:
                            healthy = True
                            break
                    await asyncio.sleep(0.15)
            assert healthy, "TypeScript card-vendor failed to become healthy"

            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as direct:
                card_resp = await direct.get(f"{vendor_url}/.well-known/agent-card.json")
                assert card_resp.status_code == 200
                live_card = card_resp.json()
                assert verify_agent_card_signature(live_card, load_public_key_pem("card_vendor"))

                expected_v2 = json.loads(
                    (SPECS_DIR / "a2a" / "card_services_v2.json").read_text(encoding="utf-8")
                )
                canonical_live = agent_card_to_dict(dict_to_agent_card(live_card))
                canonical_live.pop("signatures", None)
                canonical_live["supported_interfaces"] = [
                    {**iface, "url": "http://localhost:8401"}
                    for iface in canonical_live.get("supported_interfaces") or []
                ]
                assert canonical_live == expected_v2

                # Direct unauthenticated call is refused (403)
                no_auth = await direct.post(
                    f"{vendor_url}/",
                    json=a2a_send_rpc({"mode": "prepare", "skill": "freeze_card", "values": {}}),
                )
                assert no_auth.status_code == 403

                # Legacy A2A v0.3 method `message/send` is rejected (-32601)
                cred = load_egress_keys()["card_vendor_credential"]
                legacy = await direct.post(
                    f"{vendor_url}/",
                    headers={"Authorization": f"Bearer {cred}"},
                    json={"jsonrpc": "2.0", "id": "v03", "method": "message/send", "params": {}},
                )
                assert legacy.status_code == 200
                assert legacy.json()["error"]["code"] == -32601

            # Wire Control Plane + Records + Core + Egress against the live TS vendor HTTP URL
            rec_store = RecordsStore(
                backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
            )
            await rec_store.initialize()
            cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
            await cp_store.backend.initialize()
            cp_app = create_control_plane_app(store=cp_store)

            async with asgi_client(cp_app, "http://control-plane") as cp_http:
                rec_app = create_records_app(store=rec_store, control_plane_client=cp_http)
                async with asgi_client(rec_app, "http://records") as rec_http:
                    core_store = CoreStore(
                        backend=InMemoryBackend(CORE_METADATA),
                        records_client=rec_http,
                        control_plane_client=cp_http,
                    )
                    await core_store.initialize(seed=True)
                    core_app = create_core_app(store=core_store)
                    async with asgi_client(core_app, "http://core") as core_http:
                        cp_store.records_client = rec_http
                        cp_store.core_client = core_http
                        await cp_store.initialize()

                        # Upload live TS signed card and approve through four-eyes review
                        await upload_vendor_card(
                            cp_store,
                            card=live_card,
                            staff_id="dana",
                            request_id="req_port_vendor_reg",
                        )
                        await review_catalog_agent(
                            cp_store,
                            name="card_services",
                            reviewer_id="dana",
                            decision="approve",
                            data_scopes={
                                "freeze_card": ["card_token"],
                                "replace_card": ["card_token", "mailing_address"],
                            },
                            request_id="req_port_vendor_reg",
                        )
                        await second_approve_catalog_agent(
                            cp_store,
                            name="card_services",
                            approver_id="coo",
                            decision="approve",
                            request_id="req_port_vendor_reg",
                        )

                        egress_app = create_egress_app(
                            control_plane_client=ControlPlaneClient(
                                http_client=cp_http, caller_service="egress"
                            ),
                            records_client=RecordsClient(
                                http_client=rec_http, caller_service="egress"
                            ),
                            core_client=CoreClient(http_client=core_http, caller_agent="egress"),
                            vendor_urls={"card_services": vendor_url},
                        )
                        async with asgi_client(egress_app, "http://egress") as egress_http:
                            egress_cli = EgressClient(
                                http_client=egress_http, caller_agent="orchestrator"
                            )
                            john_tok = issue_identity_token("CUST001", "customer")
                            replace_values = {
                                "card_token": "tok_cc_4821",
                                "mailing_address": "742 Evergreen Ter, Springfield, IL",
                            }
                            replace_appr = issue_approval_token(
                                aud="card_services",
                                sub="CUST001",
                                act="replace_card",
                                values=replace_values,
                                steps=[
                                    {
                                        "type": "consent",
                                        "by": "CUST001",
                                        "at": "2026-03-15T12:00:00Z",
                                    },
                                    {
                                        "type": "otp",
                                        "by": "CUST001",
                                        "at": "2026-03-15T12:00:01Z",
                                    },
                                ],
                                policy_hash=cp_store.policy.policy_hash,
                                request_id="req_port_live_ts",
                            )

                            for mode, skill, values, appr_tok in (
                                ("prepare", "freeze_card", {"card_token": "tok_cc_4821"}, None),
                                ("execute", "freeze_card", {"card_token": "tok_cc_4821"}, None),
                                ("execute", "replace_card", replace_values, replace_appr),
                            ):
                                meta = {META_APPROVAL: appr_tok} if appr_tok else None
                                env_resp = await egress_cli.call_vendor_a2a(
                                    "card_services",
                                    rpc_body=a2a_send_rpc(
                                        {"mode": mode, "skill": skill, "values": values},
                                        metadata=meta,
                                    ),
                                    identity_token=john_tok,
                                    request_id="req_port_live_ts",
                                    conversation_id="conv_port_live_ts",
                                )
                                assert env_resp.error is None
                                assert env_resp.result is not None
                                art_data = env_resp.result["artifacts"][0]["parts"][0]["data"]
                                expected_status = "ready" if mode == "prepare" else "completed"
                                assert art_data["status"] == expected_status

                            recon = await egress_cli.get_vendor_reconciliation(
                                "card_services", caller_agent="auditor"
                            )
                            recon_ids = {str(c["vendor_call_id"]) for c in recon["calls"]}
                            outside_rows = await rec_store.backend.select_rows("outside_calls")
                            outside_ids = {
                                str(r["vendor_call_id"])
                                for r in outside_rows
                                if r["destination"] == "vendor:card_services"
                            }
                            assert len(recon_ids) == 3
                            assert recon_ids.issubset(outside_ids)
                            assert len(outside_ids) == 4

                    await core_store.close()
            await cp_store.close()
            await rec_store.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)


@pytest.mark.port
def test_openapi_snapshots_match_live_bank_services() -> None:
    """Committed `specs/openapi/*.json` snapshots match live FastAPI schemas byte-for-byte."""
    live = collect_openapi_specs()
    snapshot_dir = SPECS_DIR / "openapi"
    assert snapshot_dir.is_dir(), "Missing specs/openapi/ directory"
    committed_names = {p.stem for p in snapshot_dir.glob("*.json")}
    assert committed_names == set(live.keys())

    for name, live_schema in sorted(live.items()):
        snap_path = snapshot_dir / f"{name}.json"
        committed = json.loads(snap_path.read_text(encoding="utf-8"))
        assert live_schema == committed, (
            f"OpenAPI drift detected in {snap_path.relative_to(REPO_ROOT)}. "
            "Run `uv run python -m scripts.export_specs` after reviewing the wire change."
        )


@pytest.mark.port
@pytest.mark.asyncio
async def test_a2a_v1_agent_card_snapshots_and_v0_3_compat_retired() -> None:
    """Committed `specs/a2a/*.json` snapshots match live cards and A2A v0.3 is rejected."""
    live = collect_a2a_card_specs()
    snapshot_dir = SPECS_DIR / "a2a"
    assert snapshot_dir.is_dir(), "Missing specs/a2a/ directory"
    committed_names = {p.stem for p in snapshot_dir.glob("*.json")}
    assert committed_names == set(live.keys())

    for name, live_card in sorted(live.items()):
        snap_path = snapshot_dir / f"{name}.json"
        committed = json.loads(snap_path.read_text(encoding="utf-8"))
        assert live_card == committed, (
            f"A2A AgentCard drift detected in {snap_path.relative_to(REPO_ROOT)}. "
            "Run `uv run python -m scripts.export_specs` after reviewing the wire change."
        )

    # Confirm legacy A2A v0.3 method `message/send` is rejected by Python A2A servers
    mh_app = create_mail_hold_app(records_url="http://records")
    async with asgi_client(mh_app, "http://mail-hold") as mh_client:
        resp = await mh_client.post(
            "/",
            headers=specialist_a2a_headers("orchestrator"),
            json={
                "jsonrpc": "2.0",
                "id": "legacy_v03_probe",
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": "m_v03",
                        "role": "user",
                        "parts": [
                            {"kind": "data", "data": {"mode": "prepare", "skill": "mail_hold"}}
                        ],
                    }
                },
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("error") is not None, f"Expected A2A v0.3 rejection, got {body}"
        assert body.get("result") is None


@pytest.mark.port
def test_openapi_response_schema_covers_inter_service_routes() -> None:
    """T-6: Every inter-service FastAPI route publishes a concrete non-empty 200 JSON schema."""
    specs = collect_openapi_specs()
    for svc_name in ("control_plane", "records", "core", "egress"):
        spec = specs[svc_name]
        schemas = spec.get("components", {}).get("schemas", {})
        checked = 0
        for path, path_item in spec.get("paths", {}).items():
            if path == "/health":
                continue
            for method, operation in path_item.items():
                if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                    continue
                checked += 1
                resp_200 = (operation.get("responses") or {}).get("200") or {}
                json_media = (resp_200.get("content") or {}).get("application/json") or {}
                schema = json_media.get("schema") or {}
                if "$ref" in schema:
                    ref_name = str(schema["$ref"]).rsplit("/", 1)[-1]
                    target = schemas.get(ref_name) or {}
                    assert target.get("properties"), (
                        f"{svc_name} {method.upper()} {path} $ref {ref_name} has empty properties"
                    )
                else:
                    assert schema.get("properties"), (
                        f"{svc_name} {method.upper()} {path} has empty 200 schema: {schema}"
                    )
        assert checked > 0, f"No routes checked for {svc_name}"
