"""Unit tests for `bank.control_plane`: policy, approvals, OTP lockout, call-back gate, catalog."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from a2a.types import AgentSkill

from bank.common.approval import verify_approval_token
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.keys import load_private_key_pem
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
from bank.records.store import RECORDS_METADATA, RecordsStore


@pytest.fixture(params=["memory", "sqlite"])
async def cp_env(request: pytest.FixtureRequest, tmp_path: Path):
    rec_backend: StorageBackend
    cp_backend: StorageBackend
    if request.param == "memory":
        rec_backend = InMemoryBackend(RECORDS_METADATA)
        cp_backend = InMemoryBackend(CONTROL_PLANE_METADATA)
    else:
        rec_backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'rec.db'}")
        cp_backend = SqlBackend(CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'cp.db'}")

    rec_store = RecordsStore(backend=rec_backend, anchor_path=tmp_path / "anchors.log")
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=cp_backend, records_store=rec_store)
    await cp_store.initialize()

    app = create_control_plane_app(store=cp_store)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control-plane") as client:
        yield {"cp_store": cp_store, "rec_store": rec_store, "client": client}
    await cp_store.close()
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

    d_hold = engine.decide("mail_hold")
    assert d_hold.required_steps == []

    d_addr = engine.decide("address_change")
    assert d_addr.required_steps == ["consent", "otp"]
    assert d_addr.confirm_if_corrected is True
    assert d_addr.notify_old_address is True

    d_open_low = engine.decide("open_account", {"deposit": "750.00"})
    assert d_open_low.required_steps == ["consent"]
    assert d_open_low.disclosure == "savings-v1"

    d_open_high = engine.decide("open_account", {"deposit": "25000.00"})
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
    cust_token = issue_identity_token("CUST001", "customer")

    # 1. Create an address_change approval and test 1 wrong OTP try followed by success
    create_resp = await client.post(
        "/approvals",
        json={
            "request_id": "req_uc3",
            "conversation_id": "conv_uc3",
            "customer_id": "CUST001",
            "specialist": "address_change",
            "action": "address_change",
            "values": {
                "street": "742 Evergreen Ter",
                "city": "Springfield",
                "state": "IL",
                "zip_code": "62704",
            },
        },
    )
    assert create_resp.status_code == 200
    appr_id = create_resp.json()["approval_id"]

    await client.post(
        f"/approvals/{appr_id}/consent",
        headers={HEADER_IDENTITY: cust_token},
    )
    await client.post(f"/approvals/{appr_id}/otp/send", json={"fixed_code": "123456"})

    # Wrong try 1 -> "That code didn't match. 2 tries left."
    miss1 = (await client.post(f"/approvals/{appr_id}/otp/verify", json={"code": "000000"})).json()
    assert miss1["verified"] is False
    assert miss1["tries_left"] == 2
    assert miss1["message"] == "That code didn't match. 2 tries left."

    # Correct try 2 -> token issued!
    hit = (await client.post(f"/approvals/{appr_id}/otp/verify", json={"code": "123456"})).json()
    assert hit["verified"] is True
    assert hit["approval_status"] == "approved"
    assert hit["token"] is not None

    verified_claims = verify_approval_token(
        hit["token"],
        expected_aud="address_change",
        expected_sub="CUST001",
        expected_act="address_change",
    )
    assert verified_claims.jti == appr_id

    # 2. Next action in same conversation (`close_account`) reuses the 10-minute OTP window!
    close_appr = (
        await client.post(
            "/approvals",
            json={
                "request_id": "req_uc3",
                "conversation_id": "conv_uc3",
                "customer_id": "CUST001",
                "specialist": "close_account",
                "action": "close_account",
                "values": {"account_id": "ACC-1001", "payout_account_id": "ACC-1002"},
                "facts": {"balance": "5200.00", "address_changed_days": 0},
            },
        )
    ).json()
    completed_types = [s["type"] for s in close_appr["completed_steps"]]
    assert "otp" in completed_types

    # 3. Test 3 wrong OTP tries -> lockout + notices + possible_takeover handoff
    attack_appr = (
        await client.post(
            "/approvals",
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
    await client.post(f"/approvals/{attack_id}/otp/send", json={"fixed_code": "654321"})

    r_try1 = (
        await client.post(f"/approvals/{attack_id}/otp/verify", json={"code": "111111"})
    ).json()
    assert r_try1["message"] == "That code didn't match. 2 tries left."

    r_try2 = (
        await client.post(f"/approvals/{attack_id}/otp/verify", json={"code": "222222"})
    ).json()
    assert r_try2["message"] == "That code didn't match. 1 try left."

    r_try3 = (
        await client.post(f"/approvals/{attack_id}/otp/verify", json={"code": "333333"})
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
    cust_token = issue_identity_token("CUST001", "customer")
    priya_token = issue_identity_token("priya", "ops")

    appr = (
        await client.post(
            "/approvals",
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
                "facts": {"balance": "5200.00", "address_changed_days": 0},
            },
        )
    ).json()
    appr_id = appr["approval_id"]

    await client.post(f"/approvals/{appr_id}/consent", headers={HEADER_IDENTITY: cust_token})
    await client.post(f"/approvals/{appr_id}/otp/send", json={"fixed_code": "999888"})
    await client.post(f"/approvals/{appr_id}/otp/verify", json={"code": "999888"})

    # Priya tries to approve BEFORE logging a call-back -> refused with "Log the call-back first."
    early_resp = await client.post(
        f"/queue/{appr_id}/decide",
        headers={HEADER_IDENTITY: priya_token},
        json={"decision": "approve"},
    )
    assert early_resp.status_code == 400
    assert early_resp.json()["detail"] == "Log the call-back first."

    # Priya logs call-back with outcome "reached", then approves -> token issued!
    cb_resp = await client.post(
        f"/queue/{appr_id}/callback",
        headers={HEADER_IDENTITY: priya_token},
        json={"outcome": "reached", "notes": "Confirmed closure with John Smith on 555-0101"},
    )
    assert cb_resp.status_code == 200

    decide_resp = await client.post(
        f"/queue/{appr_id}/decide",
        headers={HEADER_IDENTITY: priya_token},
        json={"decision": "approve"},
    )
    assert decide_resp.status_code == 200
    final_appr = decide_resp.json()
    assert final_appr["status"] == "approved"
    assert final_appr["token"] is not None


@pytest.mark.asyncio
async def test_catalog_lifecycle_broad_scope_send_back_and_suspension(cp_env: dict) -> None:
    client: httpx.AsyncClient = cp_env["client"]
    dana_token = issue_identity_token("dana", "risk")
    coo_token = issue_identity_token("coo", "coo")

    # 1. Internal deploy-time registration (fixes C2 persistent catalog & Fix 3 no auto-approve)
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
    # Unreviewed registration always starts in 'pending' (no auto-approval)
    reg_pending = (
        await client.post(
            "/catalog/register",
            json={
                "card": agent_card_to_dict(addr_card),
                "image_digest": "sha256:addr_v1",
            },
        )
    ).json()
    assert reg_pending["status"] == "pending"
    assert reg_pending["reviewed_by"] is None
    assert reg_pending["second_approved_by"] is None

    # Seeded / explicit review by Dana (risk) + second approval by COO writes card_sha & digest
    rev_addr = (
        await client.post(
            "/catalog/address_change/review",
            headers={HEADER_IDENTITY: dana_token},
            json={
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
            json={"decision": "approve", "request_id": "req_seed_addr"},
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

    # Re-registering with unchanged card & image digest keeps it approved
    reg_same = (
        await client.post(
            "/catalog/register",
            json={
                "card": agent_card_to_dict(addr_card),
                "image_digest": "sha256:addr_v1",
            },
        )
    ).json()
    assert reg_same["status"] == "approved"
    assert reg_same["reviewed_by"] == "dana"
    assert reg_same["second_approved_by"] == "coo"

    # Changing image digest resets status to pending and clears prior approvals
    reg_changed = (
        await client.post(
            "/catalog/register",
            json={
                "card": agent_card_to_dict(addr_card),
                "image_digest": "sha256:addr_v2",
            },
        )
    ).json()
    assert reg_changed["status"] == "pending"
    assert reg_changed["reviewed_by"] is None
    assert reg_changed["second_approved_by"] is None

    # 2. Vendor v2 card upload + broad review + COO send-back + narrow + approve + suspend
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

    # Dana mistakenly grants mailing_address to ALL skills -> flagged broad_personal_data
    rev_broad = (
        await client.post(
            "/catalog/card_services/review",
            headers={HEADER_IDENTITY: dana_token},
            json={
                "decision": "approve",
                "data_scopes": {"*": ["card_token", "mailing_address"]},
            },
        )
    ).json()
    assert rev_broad["status"] == "reviewed"
    assert rev_broad["broad_personal_data"] is True

    # COO sends it back (requires a reason)
    no_reason = await client.post(
        "/catalog/card_services/second-approval",
        headers={HEADER_IDENTITY: coo_token},
        json={"decision": "send_back"},
    )
    assert no_reason.status_code == 400

    sent_back = (
        await client.post(
            "/catalog/card_services/second-approval",
            headers={HEADER_IDENTITY: coo_token},
            json={
                "decision": "send_back",
                "reason": "mailing_address must be scoped to replace_card only",
            },
        )
    ).json()
    assert sent_back["status"] == "pending"

    # Dana narrows scope to replace_card only -> broad_personal_data is False
    rev_narrow = (
        await client.post(
            "/catalog/card_services/review",
            headers={HEADER_IDENTITY: dana_token},
            json={
                "decision": "approve",
                "data_scopes": {
                    "freeze_card": ["card_token"],
                    "replace_card": ["card_token", "mailing_address"],
                },
            },
        )
    ).json()
    assert rev_narrow["broad_personal_data"] is False

    # COO approves
    approved = (
        await client.post(
            "/catalog/card_services/second-approval",
            headers={HEADER_IDENTITY: coo_token},
            json={"decision": "approve"},
        )
    ).json()
    assert approved["status"] == "approved"

    # Dana suspends card_services -> keys revoked
    suspended = (
        await client.post(
            "/catalog/card_services/suspend",
            headers={HEADER_IDENTITY: dana_token},
            json={"reason": "vendor_incident"},
        )
    ).json()
    assert suspended["status"] == "suspended"

    revoked_list = (await client.get("/catalog/revoked-keys")).json()["revoked_keys"]
    assert "vendor:card_services" in revoked_list
