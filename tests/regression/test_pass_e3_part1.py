"""Pass E3 Part 1 failing-first HTTP-path regression tests (Identity, Baseline, Phone OTP)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient, RecordsClient
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import (
    generate_ed25519_keypair_pem,
    load_private_key_pem,
    load_public_key_pem,
    load_service_keys,
    write_all_keys,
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
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from specialists.address_change.server import create_address_change_app
from tests.conftest import make_sync_cp_client
from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card


async def _asgi(app: Any, base_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


@pytest.mark.asyncio
async def test_e3_p1_1_control_plane_no_session_login_no_cookie_auth_no_ui_key_copy_no_seed(
    tmp_path: Path,
) -> None:
    """Part 1.1: Control plane deletes `/api/session`, `fs_identity` cookie fallback,
    `secrets/services/ui.yaml` private key copy, and `seed_catalog_approval`.
    """
    # (a) `write_all_keys` must NOT copy `web_identity` private PEM into `services/ui.yaml`
    fresh_secrets = tmp_path / "secrets"
    write_all_keys(fresh_secrets)
    assert not (fresh_secrets / "services" / "ui.yaml").exists()

    # (b) `seed_catalog_approval` is gone from `bank.control_plane.catalog`
    assert not hasattr(cp_catalog_mod, "seed_catalog_approval")

    # (c) Over HTTP, Control Plane refuses `/api/session` and ignores `fs_identity` cookies
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_http = await _asgi(
        create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
        "http://records",
    )

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="core"),
    )
    await core_store.initialize()
    core_http = await _asgi(create_core_app(store=core_store), "http://core")

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="control_plane"),
        core_client=CoreClient(http_client=core_http, caller_agent="control_plane"),
    )
    await cp_store.initialize()
    cp_http = await _asgi(create_control_plane_app(store=cp_store), "http://control-plane")

    login_resp = await cp_http.post(
        "/api/session",
        json={"username": "dana", "password": "password123"},
    )
    assert login_resp.status_code in {404, 405}

    dana_tok = issue_identity_token("dana", "risk")
    signed_v1 = build_python_signed_vendor_card("1")
    cookie_only_upload = await cp_http.post(
        "/catalog/vendor-cards",
        headers={"Cookie": f"fs_identity={dana_tok}"},
        json={"card": signed_v1},
    )
    assert cookie_only_upload.status_code == 401

    cookie_only_review = await cp_http.post(
        "/catalog/card_services/review",
        headers={"Cookie": f"fs_identity={dana_tok}"},
        json={"decision": "approve", "data_scopes": {"freeze_card": ["card_token"]}},
    )
    assert cookie_only_review.status_code == 401

    await cp_http.aclose()
    await core_http.aclose()
    await rec_http.aclose()


@pytest.mark.asyncio
async def test_e3_p1_2_deployer_signed_baseline_four_eyes_for_changes_and_auditor_separation(
    tmp_path: Path,
) -> None:
    """Part 1.2: `gen_keys` creates `deployer` Ed25519 key pair; `POST /catalog/baseline` verifies
    the deployer-signed baseline manifest (internal SHA/digest/scopes + signed `card_services` v1),
    records `catalog_baseline_approved` with actor `deployer` (never `dana` or `coo`), resets any
    later card/digest change to `pending`, and the auditor reports baseline vs four-eyes separately
    and fails if a card/digest changed after baseline without four-eyes.
    """
    # `deployer` keypair exists in generated secrets
    deployer_priv = load_private_key_pem("deployer")
    deployer_pub = load_public_key_pem("deployer")
    assert deployer_priv and deployer_pub

    from scripts.register_agents import build_signed_baseline_manifest

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    rec_http = await _asgi(rec_app, "http://records")

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="core"),
    )
    await core_store.initialize(seed=True)
    core_http = await _asgi(create_core_app(store=core_store), "http://core")

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="control_plane"),
        core_client=CoreClient(http_client=core_http, caller_agent="control_plane"),
    )
    await cp_store.initialize()
    cp_http = await _asgi(create_control_plane_app(store=cp_store), "http://control-plane")
    core_store.control_plane_client = ControlPlaneClient(http_client=cp_http, caller_service="core")
    from scripts.anchor_writer import write_anchor_once

    await write_anchor_once(records_client=rec_http, anchor_path=tmp_path / "anchors.log")

    signed_v1 = build_python_signed_vendor_card("1")
    registrar_hdr = {HEADER_SERVICE_KEY: load_service_keys()["registrar"]}

    # Wrong deployer key must be refused over HTTP
    rogue_priv, _ = generate_ed25519_keypair_pem()
    rogue_bundle = build_signed_baseline_manifest(
        vendor_card=signed_v1,
        deployer_private_key_pem=rogue_priv,
    )
    bad_resp = await cp_http.post(
        "/catalog/baseline",
        headers=registrar_hdr,
        json=rogue_bundle,
    )
    assert bad_resp.status_code in {400, 403}

    # Valid deployer-signed baseline (including `--docker` URL rewriting) activates all 5 agents
    valid_bundle = build_signed_baseline_manifest(docker_urls=True, vendor_card=signed_v1)
    ok_resp = await cp_http.post(
        "/catalog/baseline",
        headers=registrar_hdr,
        json=valid_bundle,
    )
    assert ok_resp.status_code == 200
    agents = ok_resp.json()["agents"]
    assert {a["name"] for a in agents if a["status"] == "approved"} == {
        "address_change",
        "mail_hold",
        "open_account",
        "close_account",
        "card_services",
    }

    events = await rec_store.backend.select_rows("events", order_by="seq")
    baseline_evs = [e for e in events if e["type"] == "catalog_baseline_approved"]
    assert len(baseline_evs) == 5
    for ev in baseline_evs:
        assert ev["actor"]["id"] == "deployer"
        assert ev["actor"]["id"] not in {"dana", "coo"}
    assert not any(e["type"] in {"catalog_reviewed", "catalog_second_approval"} for e in events)

    # Auditor reports baseline approvals separately from four-eyes approvals
    await write_anchor_once(records_client=rec_http, anchor_path=tmp_path / "anchors.log")
    export_1 = await rec_store.export_all(viewer_role="auditor")
    cat_1 = await cp_store.backend.select_rows("catalog", order_by="name")
    report_1 = evaluate_audit_bundle(
        export_1,
        anchor_path=tmp_path / "anchors.log",
        catalog_entries=cat_1,
        core_receipts=[],
        vendor_reconciliation={"calls": [], "cards": {}},
    )
    assert report_1["passed"] is True
    assert report_1["baseline_approvals_count"] == 5
    assert report_1["four_eyes_approvals_count"] == 0

    # If an agent's digest changes in catalog after baseline WITHOUT four-eyes, auditor MUST fail
    tampered_cat = [dict(r) for r in cat_1]
    for row in tampered_cat:
        if row["name"] == "mail_hold":
            row["image_digest"] = "sha256:unreviewed_post_baseline_change"
    report_unreviewed = evaluate_audit_bundle(
        export_1,
        anchor_path=tmp_path / "anchors.log",
        catalog_entries=tampered_cat,
        core_receipts=[],
        vendor_reconciliation={"calls": [], "cards": {}},
    )
    assert report_unreviewed["passed"] is False

    # Later vendor v2 upload resets to `pending`, then real four-eyes (`dana` -> `coo`) approves it
    signed_v2 = build_python_signed_vendor_card("2")
    dana_hdr = {HEADER_IDENTITY: issue_identity_token("dana", "risk")}
    coo_hdr = {HEADER_IDENTITY: issue_identity_token("coo", "coo")}

    up_v2 = await cp_http.post("/catalog/vendor-cards", headers=dana_hdr, json={"card": signed_v2})
    assert up_v2.status_code == 200
    assert up_v2.json()["status"] == "pending"

    rev_v2 = await cp_http.post(
        "/catalog/card_services/review",
        headers=dana_hdr,
        json={
            "decision": "approve",
            "data_scopes": {
                "freeze_card": ["card_token"],
                "replace_card": ["card_token", "mailing_address"],
            },
        },
    )
    assert rev_v2.status_code == 200
    sec_v2 = await cp_http.post(
        "/catalog/card_services/second-approval",
        headers=coo_hdr,
        json={"decision": "approve"},
    )
    assert sec_v2.status_code == 200
    assert sec_v2.json()["status"] == "approved"

    await write_anchor_once(records_client=rec_http, anchor_path=tmp_path / "anchors.log")
    export_2 = await rec_store.export_all(viewer_role="auditor")
    cat_2 = await cp_store.backend.select_rows("catalog", order_by="name")
    report_2 = evaluate_audit_bundle(
        export_2,
        anchor_path=tmp_path / "anchors.log",
        catalog_entries=cat_2,
        core_receipts=[],
        vendor_reconciliation={"calls": [], "cards": {}},
    )
    assert report_2["passed"] is True
    assert report_2["baseline_approvals_count"] == 5
    assert report_2["four_eyes_approvals_count"] == 1

    await cp_http.aclose()
    await core_http.aclose()
    await rec_http.aclose()


@pytest.mark.asyncio
async def test_e3_p1_3_otp_goes_via_egress_to_phone_simulator_with_separate_device_login(
    tmp_path: Path,
) -> None:
    """Part 1.3: Control plane stores only an HMAC; channel `/phone` and `/notices` never return
    codes; codes go through egress to the external phone simulator (`John's phone`), whose own
    device login prevents the stepped-up web session from reading the code.
    """
    from scripts.register_agents import build_signed_baseline_manifest
    from tests.regression._probe_reference import ScriptedLlm, call_tool_step, say_step
    from vendor.phone_simulator.server import create_phone_simulator_app

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_http = await _asgi(
        create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
        "http://records",
    )

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="core"),
    )
    await core_store.initialize(seed=True)
    core_http = await _asgi(create_core_app(store=core_store), "http://core")

    phone_app = create_phone_simulator_app()
    phone_http = await _asgi(phone_app, "http://phone-simulator")

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="control_plane"),
        core_client=CoreClient(http_client=core_http, caller_agent="control_plane"),
        otp_generator=lambda: "482917",
    )
    await cp_store.initialize()
    cp_http = await _asgi(create_control_plane_app(store=cp_store), "http://control-plane")
    core_store.control_plane_client = ControlPlaneClient(http_client=cp_http, caller_service="core")

    egress_app = create_egress_app(
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="egress"),
        records_client=RecordsClient(http_client=rec_http, caller_service="egress"),
        core_client=CoreClient(http_client=core_http, caller_agent="egress"),
        phone_simulator_client=phone_http,
    )
    egress_http = await _asgi(egress_app, "http://egress")
    cp_store.egress_client = EgressClient(http_client=egress_http, caller_agent="control_plane")

    # Apply baseline
    baseline = build_signed_baseline_manifest(vendor_card=build_python_signed_vendor_card("1"))
    b_resp = await cp_http.post(
        "/catalog/baseline",
        headers={HEADER_SERVICE_KEY: load_service_keys()["registrar"]},
        json=baseline,
    )
    assert b_resp.status_code == 200

    addr_llm = ScriptedLlm(
        [
            call_tool_step(
                "check_address",
                {
                    "street": "742 Evergreen Ter",
                    "city": "Springfield",
                    "state": "IL",
                    "zip_code": "62704",
                },
            ),
            call_tool_step(
                "propose_change",
                {
                    "street": "742 Evergreen Ter",
                    "city": "Springfield",
                    "state": "IL",
                    "zip_code": "62704",
                    "replace_mailing": False,
                },
            ),
            say_step("Prepared address update."),
        ]
    )
    ac_app = create_address_change_app(
        core_client=core_http,
        records_client=rec_http,
        llm=addr_llm,
    )
    ac_http = await _asgi(ac_app, "http://address-change")

    orch_llm = ScriptedLlm(
        [
            call_tool_step(
                "address_change",
                {
                    "street": "742 Evergreen Ter",
                    "city": "Springfield",
                    "state": "IL",
                    "zip_code": "62704",
                    "replace_mailing": False,
                },
            ),
            say_step("Done."),
        ]
    )
    orch_app = create_orchestrator_app(
        control_plane_client=cp_http,
        core_client=core_http,
        records_client=rec_http,
        egress_client=egress_http,
        specialist_clients={"address_change": ac_http},
        llm=orch_llm,
    )
    orch_http = await _asgi(orch_app, "http://orchestrator")

    chan_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
    await chan_store.initialize()
    chan_app = create_channel_app(
        store=chan_store,
        orchestrator_http_client=orch_http,
        control_plane_client=cp_http,
        records_client=rec_http,
    )
    chan_http = await _asgi(chan_app, "http://channel")

    john_tok = issue_identity_token("CUST001", "customer")
    john_hdr = {HEADER_IDENTITY: john_tok}

    conv_id = (await chan_http.post("/conversations", headers=john_hdr)).json()["conversation_id"]
    turn = (
        await chan_http.post(
            f"/conversations/{conv_id}/messages",
            headers=john_hdr,
            json={"message": "Change my address to 742 Evergreen Ter, Springfield, IL 62704"},
        )
    ).json()
    appr_id = turn["approval_card"]["approval_id"]

    consent_res = await chan_http.post(
        f"/conversations/{conv_id}/consent",
        headers=john_hdr,
        json={"approval_id": appr_id, "decision": "approve"},
    )
    assert consent_res.status_code == 200

    # 1. Control plane has no `/phone-outbox` route and stores only HMAC
    cp_outbox = await cp_http.get("/phone-outbox", headers=john_hdr)
    assert cp_outbox.status_code == 404
    appr_row = await cp_store.backend.select_one("approvals", where={"approval_id": appr_id})
    assert appr_row is not None
    assert "482917" not in json.dumps(appr_row)
    assert appr_row.get("otp_hmac")

    # 2. Channel `/phone` and `/notices` never return the 6-digit OTP code
    ch_phone = await chan_http.get("/phone", headers=john_hdr)
    assert "482917" not in ch_phone.text
    ch_notices = await chan_http.get("/notices", headers=john_hdr)
    assert "482917" not in ch_notices.text

    # 3. Phone simulator serves "John's phone" HTML page and rejects the bank web session
    home_html = await phone_http.get("/")
    assert home_html.status_code == 200
    assert "John's phone" in home_html.text

    unauth_msgs = await phone_http.get(
        "/device/messages",
        headers={HEADER_IDENTITY: john_tok, "Cookie": f"fs_identity={john_tok}"},
    )
    assert unauth_msgs.status_code == 401

    # 4. Separate device login unlocks John's phone and reads the OTP code
    dev_login = await phone_http.post(
        "/device/login",
        json={"phone": "555-0101", "pin": "0101"},
    )
    assert dev_login.status_code == 200
    dev_cookie = dev_login.cookies.get("phone_device_session")
    assert dev_cookie

    dev_msgs = await phone_http.get(
        "/device/messages",
        headers={"Cookie": f"phone_device_session={dev_cookie}"},
    )
    assert dev_msgs.status_code == 200
    sms_list = dev_msgs.json()["messages"]
    assert len(sms_list) >= 1
    code_match = re.search(r"\b(\d{6})\b", sms_list[-1]["body"])
    assert code_match is not None
    assert code_match.group(1) == "482917"

    # 5. Outside call to `sms:phone_simulator` is recorded in `records` without the code
    outside_rows = await rec_store.backend.select_rows("outside_calls")
    sms_outside = [r for r in outside_rows if r["destination"] == "sms:phone_simulator"]
    assert len(sms_outside) == 1
    assert "482917" not in json.dumps(sms_outside[0])

    # 6. Submitting the code completes the address change
    verify_res = await chan_http.post(
        f"/conversations/{conv_id}/otp",
        headers=john_hdr,
        json={"approval_id": appr_id, "code": code_match.group(1)},
    )
    assert verify_res.status_code == 200
    assert verify_res.json()["verified"] is True

    await chan_http.aclose()
    await orch_http.aclose()
    await ac_http.aclose()
    await egress_http.aclose()
    await phone_http.aclose()
    await cp_http.aclose()
    await core_http.aclose()
    await rec_http.aclose()
