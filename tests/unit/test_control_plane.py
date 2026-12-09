"""Unit tests for `bank.control_plane`: policy, approvals, OTP lockout, call-back gate, catalog."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from a2a.types import AgentSkill

from bank.common.approval import verify_approval_token
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import hash_key_material, load_private_key_pem, load_service_keys
from bank.common.servicing import (
    SkillExtensionSpec,
    agent_card_to_dict,
    build_servicing_agent_card,
    sign_agent_card,
)
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.policy import PolicyEngine
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from tests.conftest import wired_phone_egress


def _svc_headers(service_name: str = "orchestrator") -> dict[str, str]:
    return {HEADER_SERVICE_KEY: load_service_keys()[service_name]}


@pytest.fixture(params=["memory", "sqlite"])
async def cp_env(request: pytest.FixtureRequest, tmp_path: Path):
    rec_backend: StorageBackend
    cp_backend: StorageBackend
    core_backend: StorageBackend
    if request.param == "memory":
        rec_backend = InMemoryBackend(RECORDS_METADATA)
        cp_backend = InMemoryBackend(CONTROL_PLANE_METADATA)
        core_backend = InMemoryBackend(CORE_METADATA)
    else:
        rec_backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'rec.db'}")
        cp_backend = SqlBackend(CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'cp.db'}")
        core_backend = SqlBackend(CORE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'core.db'}")

    otp_state = {"next": "123456"}
    rec_store = RecordsStore(backend=rec_backend, anchor_path=tmp_path / "anchors.log")
    await rec_store.initialize()
    cp_store = ControlPlaneStore(
        backend=cp_backend,
        otp_generator=lambda: otp_state["next"],
    )
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as client:
        rec_app = create_records_app(store=rec_store, control_plane_client=client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            core_store = CoreStore(
                backend=core_backend,
                records_client=rec_client,
                control_plane_client=client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://core"
                ) as core_client,
                wired_phone_egress(
                    cp_client=client,
                    rec_client=rec_client,
                    core_client=core_client,
                    cp_store=cp_store,
                ) as (_, phone_client),
            ):
                cp_store.records_client = rec_client
                cp_store.core_client = core_client
                await cp_store.initialize()
                yield {
                    "cp_store": cp_store,
                    "rec_store": rec_store,
                    "core_store": core_store,
                    "client": client,
                    "phone_client": phone_client,
                    "otp_state": otp_state,
                }
            await cp_store.close()
        await core_store.close()
    await rec_store.close()


def test_policy_engine_decision_table_and_plan_order() -> None:
    engine = PolicyEngine()
    assert engine.sort_plan_actions(["close_account", "mail_hold", "address_change"]) == [
        "address_change",
        "mail_hold",
        "close_account",
    ]

    d_freeze = engine.decide("freeze_card")
    assert d_freeze.required_steps == []
    assert d_freeze.stopped is False

    d_replace = engine.decide("replace_card")
    assert d_replace.required_steps == ["consent", "otp"]
    assert d_replace.stopped is False

    d_hold = engine.decide("mail_hold")
    assert d_hold.required_steps == []

    d_addr = engine.decide("address_change")
    assert d_addr.required_steps == ["consent", "otp"]
    assert d_addr.confirm_if_corrected is True
    assert d_addr.notify_old_address is True

    d_open_low = engine.decide("open_account", {"deposit": "750.00", "sanctions_hit": False})
    assert d_open_low.required_steps == ["consent"]
    assert d_open_low.disclosure == "savings-v1"

    d_open_high = engine.decide("open_account", {"deposit": "25000.00", "sanctions_hit": False})
    assert d_open_high.required_steps == ["consent", "staff"]
    assert "deposit $25,000 is $25,000 or more" in d_open_high.reasons

    d_open_sanctions = engine.decide("open_account", {"deposit": "500.00", "sanctions_hit": True})
    assert d_open_sanctions.stopped is True
    assert d_open_sanctions.stop_tag == "sanctions_review"

    d_close_uc3 = engine.decide(
        "close_account",
        {"balance": "5200.00", "address_changed_days": 0, "reason": "voluntary"},
        recent_otp_verified=True,
    )
    assert d_close_uc3.reused_otp is True
    assert d_close_uc3.required_steps == ["consent", "staff"]
    assert d_close_uc3.callback_required is True
    assert "balance $5,200 is $1,000 or more" in d_close_uc3.reasons
    assert "address changed today" in d_close_uc3.reasons

    d_close_fraud = engine.decide("close_account", {"balance": "100.00", "reason": "fraud"})
    assert d_close_fraud.stopped is True
    assert d_close_fraud.stop_tag == "fraud_case"


@pytest.mark.asyncio
async def test_otp_retry_lockout_and_step_up_reuse_window(cp_env: dict) -> None:
    client: httpx.AsyncClient = cp_env["client"]
    rec_store: RecordsStore = cp_env["rec_store"]
    otp_state: dict[str, str] = cp_env["otp_state"]
    cust_token = issue_identity_token("CUST001", "customer")
    cust_hdrs = {**_svc_headers("channel"), HEADER_IDENTITY: cust_token}
    orch_hdrs = _svc_headers("orchestrator")

    # 1. Create an address_change approval and test 1 wrong OTP try followed by success
    otp_state["next"] = "123456"
    create_resp = await client.post(
        "/approvals",
        headers=orch_hdrs,
        json={
            "request_id": "req_uc3",
            "conversation_id": "conv_uc3",
            "customer_id": "CUST001",
            "specialist": "address_change",
            "action": "address_change",
            "planned_actions": ["address_change", "close_account"],
            "values": {
                "street": "742 Evergreen Ter",
                "city": "Springfield",
                "state": "IL",
                "zip_code": "62704",
            },
        },
    )
    assert create_resp.status_code == 200
    create_json = create_resp.json()
    appr_id = create_json["approval_id"]

    await client.post(
        f"/approvals/{appr_id}/consent",
        headers=cust_hdrs,
        json={"decision": "approve", "values_hash": create_json["values_hash"]},
    )
    await client.post(f"/approvals/{appr_id}/otp/send", headers=orch_hdrs, json={})

    # Wrong try 1 -> "That code didn't match. 2 tries left."
    miss1 = (
        await client.post(
            f"/approvals/{appr_id}/otp/verify", headers=cust_hdrs, json={"code": "000000"}
        )
    ).json()
    assert miss1["verified"] is False
    assert miss1["tries_left"] == 2
    assert miss1["message"] == "That code didn't match. 2 tries left."

    # Correct try 2 -> approved (token retrieved by orchestrator service key only)
    hit = (
        await client.post(
            f"/approvals/{appr_id}/otp/verify", headers=cust_hdrs, json={"code": "123456"}
        )
    ).json()
    assert hit["verified"] is True
    assert hit["approval_status"] == "approved"
    assert "token" not in hit

    orch_appr = (await client.get(f"/approvals/{appr_id}", headers=orch_hdrs)).json()
    assert orch_appr["token"] is not None

    verified_claims = verify_approval_token(
        orch_appr["token"],
        expected_aud="address_change",
        expected_sub="CUST001",
        expected_act="address_change",
    )
    assert verified_claims.jti == appr_id

    # 2. Next action in same conversation (`close_account`) reuses the 10-minute OTP window!
    close_appr = (
        await client.post(
            "/approvals",
            headers={**orch_hdrs, HEADER_IDENTITY: cust_token},
            json={
                "request_id": "req_uc3",
                "conversation_id": "conv_uc3",
                "customer_id": "CUST001",
                "specialist": "close_account",
                "action": "close_account",
                "values": {
                    "account_id": "ACC-1001",
                    "payout_account_id": "ACC-1002",
                    "reason": "voluntary",
                },
            },
        )
    ).json()
    completed_types = [s["type"] for s in close_appr["completed_steps"]]
    assert "otp" in completed_types

    # 3. Test 3 wrong OTP tries -> lockout + notices + possible_takeover handoff
    otp_state["next"] = "654321"
    attack_appr = (
        await client.post(
            "/approvals",
            headers=orch_hdrs,
            json={
                "request_id": "req_attack",
                "conversation_id": "conv_attack",
                "customer_id": "CUST001",
                "specialist": "address_change",
                "action": "address_change",
                "values": {
                    "street": "1 Elm St",
                    "city": "Springfield",
                    "state": "IL",
                    "zip_code": "62701",
                },
            },
        )
    ).json()
    attack_id = attack_appr["approval_id"]
    await client.post(f"/approvals/{attack_id}/otp/send", headers=orch_hdrs, json={})

    r_try1 = (
        await client.post(
            f"/approvals/{attack_id}/otp/verify", headers=cust_hdrs, json={"code": "111111"}
        )
    ).json()
    assert r_try1["message"] == "That code didn't match. 2 tries left."

    r_try2 = (
        await client.post(
            f"/approvals/{attack_id}/otp/verify", headers=cust_hdrs, json={"code": "222222"}
        )
    ).json()
    assert r_try2["message"] == "That code didn't match. 1 try left."

    r_try3 = (
        await client.post(
            f"/approvals/{attack_id}/otp/verify", headers=cust_hdrs, json={"code": "333333"}
        )
    ).json()
    assert r_try3["status"] == "locked"
    assert r_try3["tries_left"] == 0
    assert r_try3["handoff_id"].startswith("hoff_")

    notices = await rec_store.list_notices(customer_id="CUST001")
    channels = [n["channel"] for n in notices if n["request_id"] == "req_attack"]
    assert "sms" in channels and "email" in channels


@pytest.mark.asyncio
async def test_staff_queue_callback_gate_enforced(cp_env: dict) -> None:
    client: httpx.AsyncClient = cp_env["client"]
    otp_state: dict[str, str] = cp_env["otp_state"]
    otp_state["next"] = "999888"
    cust_token = issue_identity_token("CUST001", "customer")
    priya_token = issue_identity_token("priya", "ops")
    orch_hdrs = _svc_headers("orchestrator")

    appr = (
        await client.post(
            "/approvals",
            headers={**orch_hdrs, HEADER_IDENTITY: cust_token},
            json={
                "request_id": "req_close_cb",
                "conversation_id": "conv_close_cb",
                "customer_id": "CUST001",
                "specialist": "close_account",
                "action": "close_account",
                "values": {
                    "account_id": "ACC-1001",
                    "payout_account_id": "ACC-1002",
                    "reason": "voluntary",
                },
            },
        )
    ).json()
    appr_id = appr["approval_id"]

    chan_cust = {**_svc_headers("channel"), HEADER_IDENTITY: cust_token}
    await client.post(
        f"/approvals/{appr_id}/consent",
        headers=chan_cust,
        json={"decision": "approve", "values_hash": appr["values_hash"]},
    )
    await client.post(f"/approvals/{appr_id}/otp/send", headers=orch_hdrs, json={})
    await client.post(
        f"/approvals/{appr_id}/otp/verify",
        headers=chan_cust,
        json={"code": "999888"},
    )

    # Priya tries to approve BEFORE logging a call-back -> refused with "Log the call-back first."
    early_resp = await client.post(
        f"/queue/{appr_id}/decision",
        headers={HEADER_IDENTITY: priya_token},
        json={"decision": "approve"},
    )
    assert early_resp.status_code == 409
    assert early_resp.json()["message"] == "Log the call-back first."

    # Priya logs call-back with outcome "reached", then approves -> approved (token hidden)
    cb_resp = await client.post(
        f"/queue/{appr_id}/callback",
        headers={HEADER_IDENTITY: priya_token},
        json={"outcome": "reached", "notes": "Confirmed closure with John Smith on 555-0101"},
    )
    assert cb_resp.status_code == 200

    decide_resp = await client.post(
        f"/queue/{appr_id}/decision",
        headers={HEADER_IDENTITY: priya_token},
        json={"decision": "approve"},
    )
    assert decide_resp.status_code == 200
    final_appr = decide_resp.json()
    assert final_appr["status"] == "approved"
    assert "token" not in final_appr

    orch_appr = (await client.get(f"/approvals/{appr_id}", headers=orch_hdrs)).json()
    assert orch_appr["token"] is not None


@pytest.mark.asyncio
async def test_catalog_lifecycle_broad_scope_send_back_and_suspension(cp_env: dict) -> None:
    client: httpx.AsyncClient = cp_env["client"]
    dana_token = issue_identity_token("dana", "risk")
    coo_token = issue_identity_token("coo", "coo")
    reg_hdrs = _svc_headers("registrar")

    addr_card = build_servicing_agent_card(
        name="address_change",
        description="Address specialist",
        url="http://localhost:8201",
        version="1.0.0",
        display_name="Address Change",
        owner="Springfield IT",
        risk_tier="low",
        skills=[
            AgentSkill(
                id="address_change",
                name="Address Change",
                description="Update address",
                tags=["address"],
            )
        ],
        skill_specs={
            "address_change": SkillExtensionSpec(
                input_schema={"type": "object"},
                data_scope=["street", "city", "state", "zip_code"],
            )
        },
    )
    reg_pending = (
        await client.post(
            "/catalog/register",
            headers=reg_hdrs,
            json={
                "card": agent_card_to_dict(addr_card),
                "image_digest": "sha256:addr_v1",
            },
        )
    ).json()
    assert reg_pending["status"] == "pending"
    assert reg_pending["reviewed_by"] is None
    assert reg_pending["second_approved_by"] is None
    addr_sha = reg_pending["card_sha"]

    rev_addr = (
        await client.post(
            "/catalog/address_change/review",
            headers={HEADER_IDENTITY: dana_token},
            json={
                "card_sha": addr_sha,
                "decision": "approve",
                "data_scopes": {
                    "address_change": ["street", "city", "state", "zip_code"],
                },
                "request_id": "req_seed_addr",
            },
        )
    ).json()
    assert rev_addr["status"] == "reviewed"
    assert rev_addr["reviewed_by"] == "dana"

    reg1 = (
        await client.post(
            "/catalog/address_change/second-approval",
            headers={HEADER_IDENTITY: coo_token},
            json={"card_sha": addr_sha, "decision": "approve", "request_id": "req_seed_addr"},
        )
    ).json()
    assert reg1["status"] == "approved"
    assert reg1["reviewed_by"] == "dana"
    assert reg1["second_approved_by"] == "coo"

    rec_store: RecordsStore = cp_env["rec_store"]
    seed_events = await rec_store.backend.select_rows(
        "events", where={"request_id": "req_seed_addr"}
    )
    sec_ev = next(e for e in seed_events if e["type"] == "catalog_second_approval")
    assert sec_ev["actor"]["id"] == "coo"
    assert sec_ev["data"]["reviewer"] == "dana"
    assert sec_ev["data"]["second_approver"] == "coo"
    assert sec_ev["data"]["card_sha"] == reg1["card_sha"]
    assert sec_ev["data"]["image_digest"] == "sha256:addr_v1"

    reg_same = (
        await client.post(
            "/catalog/register",
            headers=reg_hdrs,
            json={
                "card": agent_card_to_dict(addr_card),
                "image_digest": "sha256:addr_v1",
            },
        )
    ).json()
    assert reg_same["status"] == "approved"
    assert reg_same["reviewed_by"] == "dana"
    assert reg_same["second_approved_by"] == "coo"

    reg_changed = (
        await client.post(
            "/catalog/register",
            headers=reg_hdrs,
            json={
                "card": agent_card_to_dict(addr_card),
                "image_digest": "sha256:addr_v2",
            },
        )
    ).json()
    assert reg_changed["status"] == "pending"
    assert reg_changed["reviewed_by"] is None
    assert reg_changed["second_approved_by"] is None

    vendor_v2 = build_servicing_agent_card(
        name="card_services",
        description="Card Services v2",
        url="http://localhost:8401",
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
    signed_vendor = sign_agent_card(vendor_v2, load_private_key_pem("card_vendor"))

    up_resp = await client.post(
        "/catalog/vendor-cards",
        headers={HEADER_IDENTITY: dana_token},
        json={"card": agent_card_to_dict(signed_vendor)},
    )
    assert up_resp.status_code == 200
    assert up_resp.json()["status"] == "pending"
    vendor_sha = up_resp.json()["card_sha"]

    rev_broad = (
        await client.post(
            "/catalog/card_services/review",
            headers={HEADER_IDENTITY: dana_token},
            json={
                "card_sha": vendor_sha,
                "decision": "approve",
                "data_scopes": {"*": ["card_token", "mailing_address"]},
            },
        )
    ).json()
    assert rev_broad["status"] == "reviewed"
    assert rev_broad["broad_personal_data"] is True

    no_reason = await client.post(
        "/catalog/card_services/second-approval",
        headers={HEADER_IDENTITY: coo_token},
        json={"card_sha": vendor_sha, "decision": "send_back"},
    )
    assert no_reason.status_code == 400

    sent_back = (
        await client.post(
            "/catalog/card_services/second-approval",
            headers={HEADER_IDENTITY: coo_token},
            json={
                "card_sha": vendor_sha,
                "decision": "send_back",
                "reason": "mailing_address must be scoped to replace_card only",
            },
        )
    ).json()
    assert sent_back["status"] == "pending"

    rev_narrow = (
        await client.post(
            "/catalog/card_services/review",
            headers={HEADER_IDENTITY: dana_token},
            json={
                "card_sha": vendor_sha,
                "decision": "approve",
                "data_scopes": {
                    "freeze_card": ["card_token"],
                    "replace_card": ["card_token", "mailing_address"],
                },
            },
        )
    ).json()
    assert rev_narrow["broad_personal_data"] is False

    approved = (
        await client.post(
            "/catalog/card_services/second-approval",
            headers={HEADER_IDENTITY: coo_token},
            json={"card_sha": vendor_sha, "decision": "approve"},
        )
    ).json()
    assert approved["status"] == "approved"

    suspended = (
        await client.post(
            "/catalog/card_services/suspend",
            headers={HEADER_IDENTITY: dana_token},
            json={"reason": "vendor_incident"},
        )
    ).json()
    assert suspended["status"] == "suspended"

    revoked_hashes = (
        await client.get("/catalog/revoked-keys", headers=_svc_headers("core"))
    ).json()["revoked_key_hashes"]
    assert hash_key_material("vendor:card_services") in revoked_hashes


@pytest.mark.asyncio
async def test_baseline_replay_guard_and_idempotency(cp_env: dict) -> None:
    """Baseline apply is idempotent on unchanged rows and 409 on suspended/reviewed/drifted."""
    from scripts.register_agents import build_signed_baseline_manifest
    from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card

    client: httpx.AsyncClient = cp_env["client"]
    registrar_hdr = _svc_headers("registrar")
    dana_hdr = {HEADER_IDENTITY: issue_identity_token("dana", "risk")}
    coo_hdr = {HEADER_IDENTITY: issue_identity_token("coo", "coo")}

    v1_card = build_python_signed_vendor_card("1")
    bundle_v1 = build_signed_baseline_manifest(vendor_card=v1_card)

    # 1. Initial baseline apply succeeds
    r1 = await client.post("/catalog/baseline", headers=registrar_hdr, json=bundle_v1)
    assert r1.status_code == 200
    assert {a["name"] for a in r1.json()["agents"] if a["status"] == "approved"} == {
        "address_change",
        "mail_hold",
        "open_account",
        "close_account",
        "card_services",
    }

    # 2. Re-applying the identical baseline to unchanged baseline rows is idempotent
    r2 = await client.post("/catalog/baseline", headers=registrar_hdr, json=bundle_v1)
    assert r2.status_code == 200

    # 3. Baseline with a different digest on an existing baseline row is refused (409)
    bundle_changed_digest = build_signed_baseline_manifest(
        image_digest="sha256:different_digest", vendor_card=v1_card
    )
    r_drift = await client.post(
        "/catalog/baseline", headers=registrar_hdr, json=bundle_changed_digest
    )
    assert r_drift.status_code == 409

    # 4. Upload v2 vendor card (resets pending/reviewed_by=None); baseline manifest for v2 MUST
    # still be refused (409) before four-eyes review — post-baseline updates require risk + coo
    v2_card = build_python_signed_vendor_card("2")
    up_v2 = await client.post("/catalog/vendor-cards", headers=dana_hdr, json={"card": v2_card})
    assert up_v2.status_code == 200
    assert up_v2.json()["status"] == "pending"
    v2_sha = up_v2.json()["card_sha"]
    bundle_v2 = build_signed_baseline_manifest(vendor_card=v2_card)
    r_bypass_before_review = await client.post(
        "/catalog/baseline", headers=registrar_hdr, json=bundle_v2
    )
    assert r_bypass_before_review.status_code == 409

    rev_v2 = await client.post(
        "/catalog/card_services/review",
        headers=dana_hdr,
        json={
            "card_sha": v2_sha,
            "decision": "approve",
            "data_scopes": {
                "freeze_card": ["card_token"],
                "replace_card": ["card_token", "mailing_address"],
            },
        },
    )
    assert rev_v2.status_code == 200
    sec_v2 = await client.post(
        "/catalog/card_services/second-approval",
        headers=coo_hdr,
        json={"card_sha": v2_sha, "decision": "approve"},
    )
    assert sec_v2.status_code == 200

    r_replay_four_eyes = await client.post(
        "/catalog/baseline", headers=registrar_hdr, json=bundle_v1
    )
    assert r_replay_four_eyes.status_code == 409

    # Even a fresh baseline manifest signed for v2 cannot overwrite a four-eyes approved row
    r_replay_v2_on_four_eyes = await client.post(
        "/catalog/baseline", headers=registrar_hdr, json=bundle_v2
    )
    assert r_replay_v2_on_four_eyes.status_code == 409

    # Independent auditor also flags any forged second catalog_baseline_approved event on new SHA
    from bank.records.auditor import _check_catalog_governance

    gov_check = _check_catalog_governance(
        events=[
            {
                "seq": 1,
                "type": "catalog_baseline_approved",
                "actor": {"kind": "service", "id": "deployer"},
                "data": {
                    "agent": "card_services",
                    "card_sha": "sha_v1",
                    "image_digest": "vendor:1.0.0",
                },
            },
            {
                "seq": 2,
                "type": "catalog_baseline_approved",
                "actor": {"kind": "service", "id": "deployer"},
                "data": {
                    "agent": "card_services",
                    "card_sha": "sha_v2",
                    "image_digest": "vendor:2.0.0",
                },
            },
        ],
        catalog_entries=[
            {
                "name": "card_services",
                "status": "approved",
                "card_sha": "sha_v2",
                "image_digest": "vendor:2.0.0",
            }
        ],
    )
    assert any("overwrote initial baseline" in err for err in gov_check.missing_approvals)

    # 5. Suspending an untouched baseline agent (`mail_hold`) also blocks baseline replay (409)
    susp = await client.post(
        "/catalog/mail_hold/suspend",
        headers=dana_hdr,
        json={"reason": "incident"},
    )
    assert susp.status_code == 200

    bundle_internal_only = build_signed_baseline_manifest()
    r_replay_suspended = await client.post(
        "/catalog/baseline", headers=registrar_hdr, json=bundle_internal_only
    )
    assert r_replay_suspended.status_code == 409
    cat = (await client.get("/catalog", headers=dana_hdr)).json()["agents"]
    by_name = {a["name"]: a for a in cat}
    assert by_name["mail_hold"]["status"] == "suspended"
    assert by_name["card_services"]["second_approved_by"] == "coo"


@pytest.mark.asyncio
async def test_approval_subject_mismatch_and_same_person_second_approval_rejected(
    cp_env: dict,
) -> None:
    """T-4 (`approval.py:164`, `catalog.py:615`): Reject wrong-sub token and self four-eyes."""
    from bank.common.approval import ApprovalTokenError, issue_approval_token
    from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card

    tok = issue_approval_token(
        aud="address_change",
        sub="CUST001",
        act="address_change",
        values={"street": "1 Main St"},
        steps=[{"type": "consent", "at": "2026-11-28T00:00:00Z"}],
        policy_hash="pol_1",
        request_id="req_t4_sub",
    )
    with pytest.raises(ApprovalTokenError, match="subject mismatch"):
        verify_approval_token(
            tok,
            expected_aud="address_change",
            expected_sub="CUST002",
            expected_act="address_change",
        )

    client: httpx.AsyncClient = cp_env["client"]
    dana_hdr = {HEADER_IDENTITY: issue_identity_token("dana", "risk")}
    dana_coo_hdr = {HEADER_IDENTITY: issue_identity_token("dana", "coo")}
    up = await client.post(
        "/catalog/vendor-cards",
        headers=dana_hdr,
        json={"card": build_python_signed_vendor_card("1")},
    )
    assert up.status_code == 200
    v1_sha = up.json()["card_sha"]
    rev = await client.post(
        "/catalog/card_services/review",
        headers=dana_hdr,
        json={
            "card_sha": v1_sha,
            "decision": "approve",
            "data_scopes": {"freeze_card": ["card_token"]},
        },
    )
    assert rev.status_code == 200
    same_person = await client.post(
        "/catalog/card_services/second-approval",
        headers=dana_coo_hdr,
        json={"card_sha": v1_sha, "decision": "approve"},
    )
    assert same_person.status_code == 400
    assert "different person" in same_person.text.lower()


@pytest.mark.asyncio
async def test_review_card_sha_mismatch_and_interleaved_reregister_refused(cp_env: dict) -> None:
    """A-5: Catalog review & second approval bind `card_sha` atomically and refuse stale SHAs."""
    from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card

    client: httpx.AsyncClient = cp_env["client"]
    dana_hdr = {HEADER_IDENTITY: issue_identity_token("dana", "risk")}
    coo_hdr = {HEADER_IDENTITY: issue_identity_token("coo", "coo")}

    up_v1 = await client.post(
        "/catalog/vendor-cards",
        headers=dana_hdr,
        json={"card": build_python_signed_vendor_card("1")},
    )
    assert up_v1.status_code == 200
    v1_sha = up_v1.json()["card_sha"]

    # Missing card_sha -> 422; wrong card_sha -> 409
    r_missing = await client.post(
        "/catalog/card_services/review",
        headers=dana_hdr,
        json={"decision": "approve", "data_scopes": {"freeze_card": ["card_token"]}},
    )
    assert r_missing.status_code == 422
    r_wrong = await client.post(
        "/catalog/card_services/review",
        headers=dana_hdr,
        json={
            "card_sha": "sha_wrong",
            "decision": "approve",
            "data_scopes": {"freeze_card": ["card_token"]},
        },
    )
    assert r_wrong.status_code == 409

    # Review v1 cleanly, then upload v2 before COO signs off -> stale v1 second approval is 409!
    r_rev = await client.post(
        "/catalog/card_services/review",
        headers=dana_hdr,
        json={
            "card_sha": v1_sha,
            "decision": "approve",
            "data_scopes": {"freeze_card": ["card_token"]},
        },
    )
    assert r_rev.status_code == 200
    up_v2 = await client.post(
        "/catalog/vendor-cards",
        headers=dana_hdr,
        json={"card": build_python_signed_vendor_card("2")},
    )
    assert up_v2.status_code == 200
    assert up_v2.json()["card_sha"] != v1_sha
    r_stale_coo = await client.post(
        "/catalog/card_services/second-approval",
        headers=coo_hdr,
        json={"card_sha": v1_sha, "decision": "approve"},
    )
    assert r_stale_coo.status_code == 409
    # Verify card_services remained pending (not approved without reviewer)
    cat = (await client.get("/catalog", headers=dana_hdr)).json()["agents"]
    row = next(a for a in cat if a["name"] == "card_services")
    assert row["status"] == "pending" and row["reviewed_by"] is None


@pytest.mark.asyncio
async def test_staff_decision_tx_preserves_concurrent_steps(cp_env: dict) -> None:
    """A-5: Concurrent staff decision + customer consent do not overwrite each other's steps."""
    import asyncio

    client: httpx.AsyncClient = cp_env["client"]
    otp_state: dict[str, str] = cp_env["otp_state"]
    otp_state["next"] = "555666"
    cust_tok = issue_identity_token("CUST001", "customer")
    priya_tok = issue_identity_token("priya", "ops")
    orch_hdrs = _svc_headers("orchestrator")
    chan_cust = {**_svc_headers("channel"), HEADER_IDENTITY: cust_tok}

    appr = (
        await client.post(
            "/approvals",
            headers={**orch_hdrs, HEADER_IDENTITY: cust_tok},
            json={
                "request_id": "req_staff_tx",
                "conversation_id": "conv_staff_tx",
                "customer_id": "CUST001",
                "specialist": "close_account",
                "action": "close_account",
                "values": {
                    "account_id": "ACC-1001",
                    "payout_account_id": "ACC-1002",
                    "reason": "voluntary",
                },
            },
        )
    ).json()
    appr_id = appr["approval_id"]
    await client.post(f"/approvals/{appr_id}/otp/send", headers=orch_hdrs, json={})
    await client.post(
        f"/approvals/{appr_id}/otp/verify", headers=chan_cust, json={"code": "555666"}
    )
    await client.post(
        f"/queue/{appr_id}/callback",
        headers={HEADER_IDENTITY: priya_tok},
        json={"outcome": "reached", "notes": "Verified with John"},
    )

    # Race customer consent + staff approval concurrently: both steps must survive and finalize!
    r_consent, r_staff = await asyncio.gather(
        client.post(
            f"/approvals/{appr_id}/consent",
            headers=chan_cust,
            json={"decision": "approve", "values_hash": appr["values_hash"]},
        ),
        client.post(
            f"/queue/{appr_id}/decision",
            headers={HEADER_IDENTITY: priya_tok},
            json={"decision": "approve"},
        ),
    )
    assert r_consent.status_code == 200
    assert r_staff.status_code == 200
    final = (await client.get(f"/approvals/{appr_id}", headers=orch_hdrs)).json()
    assert final["status"] == "approved"
    assert {s["type"] for s in final["completed_steps"]} == {"consent", "otp", "staff"}
    assert final["token"] is not None
