"""Unit tests for `bank.core`: auth matrix, `(jti, step)` idempotency, funds, and closure."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from bank.common.approval import ApprovalStepRecord, issue_approval_token
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import load_agent_keys
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.catalog import register_internal_agent, suspend_catalog_agent
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore


@pytest.fixture(params=["memory", "sqlite"])
async def core_env(request: pytest.FixtureRequest, tmp_path: Path):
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

    rec_store = RecordsStore(backend=rec_backend, anchor_path=tmp_path / "anchors.log")
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=cp_backend)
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
                backend=core_backend,
                records_client=rec_client,
                control_plane_client=cp_client,
                revoked_cache_ttl=0.0,
            )
            await core_store.initialize(seed=True)
            app = create_core_app(store=core_store)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://core"
            ) as client:
                yield {
                    "core_store": core_store,
                    "cp_store": cp_store,
                    "rec_store": rec_store,
                    "client": client,
                }
            await core_store.close()
        await cp_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_core_auth_matrix_refuses_and_records_blocked_attempts(core_env: dict) -> None:
    """Build Plan §3.3: missing identity, wrong customer, bad/replayed token, revoked key."""
    client: httpx.AsyncClient = core_env["client"]
    rec_store: RecordsStore = core_env["rec_store"]
    cp_store: ControlPlaneStore = core_env["cp_store"]

    john_id = issue_identity_token("CUST001", "customer")
    agent_keys = load_agent_keys()
    close_key = str(agent_keys["close_account"]["key"])
    addr_key = str(agent_keys["address_change"]["key"])

    # 1. Missing agent key
    r_no_key = await client.get(
        "/customers/CUST001/facts",
        headers={HEADER_IDENTITY: john_id, HEADER_REQUEST_ID: "req_auth"},
    )
    assert r_no_key.status_code == 401

    # 2. Missing identity token
    r_no_id = await client.get(
        "/customers/CUST001/facts",
        headers={HEADER_AGENT_KEY: close_key, HEADER_REQUEST_ID: "req_auth"},
    )
    assert r_no_id.status_code == 401

    # 3. Wrong customer scope (John's token trying to read Maria CUST002)
    r_wrong_cust = await client.get(
        "/customers/CUST002/facts",
        headers={
            HEADER_AGENT_KEY: close_key,
            HEADER_IDENTITY: john_id,
            HEADER_REQUEST_ID: "req_auth",
        },
    )
    assert r_wrong_cust.status_code == 403
    assert r_wrong_cust.json()["code"] == "customer_scope_mismatch"

    # 4. Missing approval token on mutation
    addr_vals = {
        "street": "742 Evergreen Ter",
        "city": "Springfield",
        "state": "IL",
        "zip_code": "62704",
        "replace_mailing": False,
    }
    r_no_appr = await client.post(
        "/customers/CUST001/address",
        headers={
            HEADER_AGENT_KEY: addr_key,
            HEADER_IDENTITY: john_id,
            HEADER_REQUEST_ID: "req_auth",
        },
        json=addr_vals,
    )
    assert r_no_appr.status_code == 403
    assert r_no_appr.json()["code"] == "missing_approval_token"

    # 5. Expired approval token
    expired_appr = issue_approval_token(
        aud="address_change",
        sub="CUST001",
        act="address_change",
        values=addr_vals,
        steps=[ApprovalStepRecord(type="consent", at="2026-03-15T00:00:00Z")],
        policy_hash="pol_1",
        request_id="req_auth",
        now=1_000_000,
        ttl_seconds=60,
    )
    r_exp = await client.post(
        "/customers/CUST001/address",
        headers={
            HEADER_AGENT_KEY: addr_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: expired_appr,
            HEADER_REQUEST_ID: "req_auth",
        },
        json=addr_vals,
    )
    assert r_exp.status_code == 403
    assert r_exp.json()["code"] == "expired_approval_token"

    # 6. Wrong values hash (token approved for 742 Evergreen Ter, caller sends 999 Attacker St)
    valid_appr = issue_approval_token(
        aud="address_change",
        sub="CUST001",
        act="address_change",
        values=addr_vals,
        steps=[ApprovalStepRecord(type="consent", at="2026-03-15T00:00:00Z")],
        policy_hash="pol_1",
        request_id="req_auth",
    )
    r_bad_vals = await client.post(
        "/customers/CUST001/address",
        headers={
            HEADER_AGENT_KEY: addr_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: valid_appr,
            HEADER_REQUEST_ID: "req_auth",
        },
        json={**addr_vals, "street": "999 Attacker St"},
    )
    assert r_bad_vals.status_code == 403
    assert r_bad_vals.json()["code"] == "values_hash_mismatch"

    # 7. Valid single-use execution succeeds, then un-keyed replay of the same token is refused
    r_ok = await client.post(
        "/customers/CUST001/address",
        headers={
            HEADER_AGENT_KEY: addr_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: valid_appr,
            HEADER_REQUEST_ID: "req_auth",
        },
        json=addr_vals,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["action"] == "address_change"

    r_replay = await client.post(
        "/customers/CUST001/address",
        headers={
            HEADER_AGENT_KEY: addr_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: valid_appr,
            HEADER_REQUEST_ID: "req_auth",
        },
        json=addr_vals,
    )
    assert r_replay.status_code == 409
    assert r_replay.json()["code"] == "replayed_approval_token"

    # 8. Revoked agent key is refused
    from a2a.types import AgentSkill

    from bank.common.servicing import SkillExtensionSpec, build_servicing_agent_card

    dummy_card = build_servicing_agent_card(
        name="address_change",
        description="Address",
        url="http://localhost:8201",
        version="1.0.0",
        display_name="Address",
        owner="IT",
        risk_tier="low",
        skills=[AgentSkill(id="address_change", name="Address", description="Address", tags=["a"])],
        skill_specs={"address_change": SkillExtensionSpec(input_schema={}, data_scope=[])},
    )
    await register_internal_agent(cp_store, card=dummy_card, image_digest="sha256:1")
    await suspend_catalog_agent(cp_store, name="address_change", staff_id="dana")

    r_revoked = await client.get(
        "/customers/CUST001/facts",
        headers={
            HEADER_AGENT_KEY: addr_key,
            HEADER_IDENTITY: john_id,
            HEADER_REQUEST_ID: "req_auth",
        },
    )
    assert r_revoked.status_code == 403
    assert r_revoked.json()["code"] == "revoked_agent_key"

    # Verify all 8 refusals wrote blocked_attempt events to records
    timeline = await rec_store.get_request_timeline("req_auth", viewer_role="auditor")
    blocked = [e for e in timeline["events"] if e["type"] == "blocked_attempt"]
    assert len(blocked) == 8


@pytest.mark.asyncio
async def test_core_idempotent_multi_step_close_and_insufficient_funds(core_env: dict) -> None:
    """Build Plan §2.3 & §3.3: `(jti, step)` idempotency, insufficient funds, payout, cancel."""
    client: httpx.AsyncClient = core_env["client"]
    john_id = issue_identity_token("CUST001", "customer")
    maria_id = issue_identity_token("CUST002", "customer")
    agent_keys = load_agent_keys()
    close_key = str(agent_keys["close_account"]["key"])
    open_key = str(agent_keys["open_account"]["key"])

    # 1. Maria ($3,400 in ACC-2001) tries $7,500 -> insufficient_funds + $750 suggestion
    maria_vals = {
        "account_type": "savings",
        "initial_deposit": "7500.00",
        "funding_account_id": "ACC-2001",
    }
    maria_appr = issue_approval_token(
        aud="open_account",
        sub="CUST002",
        act="open_account",
        values=maria_vals,
        steps=[ApprovalStepRecord(type="consent", at="2026-03-15T00:00:00Z")],
        policy_hash="pol_1",
        request_id="req_uc2",
    )
    r_typo = await client.post(
        "/accounts/open",
        headers={
            HEADER_AGENT_KEY: open_key,
            HEADER_IDENTITY: maria_id,
            HEADER_APPROVAL: maria_appr,
            HEADER_IDEMPOTENCY_STEP: "open",
            HEADER_REQUEST_ID: "req_uc2",
        },
        json=maria_vals,
    )
    assert r_typo.status_code == 400
    body_typo = r_typo.json()
    assert body_typo["code"] == "insufficient_funds"
    assert body_typo["available_balance"] == "3400.00"
    assert body_typo["suggested_amount"] == "750.00"

    # 2. John closes ACC-1001 ($5,200) -> transfer to ACC-1002 -> close -> cancel tok_deb_1001
    close_vals = {
        "account_id": "ACC-1001",
        "payout_account_id": "ACC-1002",
        "amount": "5200.00",
        "reason": "voluntary",
    }
    close_appr = issue_approval_token(
        aud="close_account",
        sub="CUST001",
        act="close_account",
        values=close_vals,
        steps=[
            ApprovalStepRecord(type="consent", at="2026-03-15T00:00:00Z"),
            ApprovalStepRecord(type="otp", at="2026-03-15T00:01:00Z"),
            ApprovalStepRecord(
                type="staff",
                by="priya",
                callback="reached",
                at="2026-03-15T00:05:00Z",
            ),
        ],
        policy_hash="pol_1",
        request_id="req_uc3",
    )

    # Tampered amount against approved payout account must be refused (values_hash_mismatch)
    r_bad_payout = await client.post(
        "/accounts/ACC-1001/transfer",
        headers={
            HEADER_AGENT_KEY: close_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: close_appr,
            HEADER_IDEMPOTENCY_STEP: "transfer",
            HEADER_REQUEST_ID: "req_uc3",
        },
        json={
            "to_account_id": "ACC-1002",
            "amount": "5000.00",
            "reason": "voluntary",
        },
    )
    assert r_bad_payout.status_code == 403
    assert r_bad_payout.json()["code"] == "values_hash_mismatch"

    # Even if signed for ACC-2001, Core still refuses payout to an account not owned by John
    unowned_payout_vals = {
        "account_id": "ACC-1001",
        "payout_account_id": "ACC-2001",
        "amount": "5200.00",
        "reason": "voluntary",
    }
    unowned_payout_appr = issue_approval_token(
        aud="close_account",
        sub="CUST001",
        act="close_account",
        values=unowned_payout_vals,
        steps=[ApprovalStepRecord(type="consent", at="2026-03-15T00:00:00Z")],
        policy_hash="pol_1",
        request_id="req_uc3",
    )
    r_unowned_payout = await client.post(
        "/accounts/ACC-1001/transfer",
        headers={
            HEADER_AGENT_KEY: close_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: unowned_payout_appr,
            HEADER_IDEMPOTENCY_STEP: "transfer",
            HEADER_REQUEST_ID: "req_uc3",
        },
        json={
            "to_account_id": "ACC-2001",
            "amount": "5200.00",
            "reason": "voluntary",
        },
    )
    assert r_unowned_payout.status_code == 403
    assert r_unowned_payout.json()["code"] == "payout_account_not_on_file"

    # Step 1: Transfer $5,200 from ACC-1001 to ACC-1002
    r_tx1 = await client.post(
        "/accounts/ACC-1001/transfer",
        headers={
            HEADER_AGENT_KEY: close_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: close_appr,
            HEADER_IDEMPOTENCY_STEP: "transfer",
            HEADER_REQUEST_ID: "req_uc3",
        },
        json={
            "to_account_id": "ACC-1002",
            "amount": "5200.00",
            "reason": "voluntary",
        },
    )
    assert r_tx1.status_code == 200
    tx_receipt_1 = r_tx1.json()
    assert tx_receipt_1["after"]["to_balance"] == "20200.00"

    # Repeating Step 1 with the same (jti, "transfer") key returns the ORIGINAL receipt!
    r_tx_retry = await client.post(
        "/accounts/ACC-1001/transfer",
        headers={
            HEADER_AGENT_KEY: close_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: close_appr,
            HEADER_IDEMPOTENCY_STEP: "transfer",
            HEADER_REQUEST_ID: "req_uc3",
        },
        json={
            "to_account_id": "ACC-1002",
            "amount": "5200.00",
            "reason": "voluntary",
        },
    )
    assert r_tx_retry.status_code == 200
    assert r_tx_retry.json()["receipt_id"] == tx_receipt_1["receipt_id"]

    # Step 2: Close ACC-1001
    r_close = await client.post(
        "/accounts/ACC-1001/close",
        headers={
            HEADER_AGENT_KEY: close_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: close_appr,
            HEADER_IDEMPOTENCY_STEP: "close",
            HEADER_REQUEST_ID: "req_uc3",
        },
        json={
            "payout_account_id": "ACC-1002",
            "reason": "voluntary",
        },
    )
    assert r_close.status_code == 200
    assert r_close.json()["after"]["status"] == "closed"

    # Step 3: Cancel linked debit card tok_deb_1001
    r_cancel = await client.post(
        "/cards/tok_deb_1001/cancel",
        headers={
            HEADER_AGENT_KEY: close_key,
            HEADER_IDENTITY: john_id,
            HEADER_APPROVAL: close_appr,
            HEADER_IDEMPOTENCY_STEP: "cancel_card",
            HEADER_REQUEST_ID: "req_uc3",
        },
        json={
            "account_id": "ACC-1001",
            "payout_account_id": "ACC-1002",
            "amount": "5200.00",
            "reason": "voluntary",
        },
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["after"]["status"] == "cancelled"

    # Verify final state via /customers/CUST001/facts
    facts = (
        await client.get(
            "/customers/CUST001/facts",
            headers={HEADER_AGENT_KEY: close_key, HEADER_IDENTITY: john_id},
        )
    ).json()
    assert facts["balances"] == {"ACC-1002": "20200.00"}
    deb_card = next(c for c in facts["cards"] if c["card_id"] == "tok_deb_1001")
    assert deb_card["status"] == "cancelled"


@pytest.mark.asyncio
async def test_mail_hold_past_date_floor_and_idempotency(core_env: dict) -> None:
    """A-5: Core refuses past-dated mail holds and deduplicates identical retries."""
    from datetime import date, timedelta

    client: httpx.AsyncClient = core_env["client"]
    core_store: CoreStore = core_env["core_store"]
    john_id = issue_identity_token("CUST001", "customer")
    mh_key = str(load_agent_keys()["mail_hold"]["key"])
    hdrs = {
        HEADER_AGENT_KEY: mh_key,
        HEADER_IDENTITY: john_id,
        HEADER_REQUEST_ID: "req_mh_a5",
    }

    past_start = (date.today() - timedelta(days=5)).isoformat()
    past_end = (date.today() + timedelta(days=5)).isoformat()
    r_past = await client.post(
        "/customers/CUST001/mail-hold",
        headers=hdrs,
        json={"start_date": past_start, "end_date": past_end},
    )
    assert r_past.status_code == 400
    assert r_past.json()["code"] == "past_start_date"

    fut_start = (date.today() + timedelta(days=3)).isoformat()
    fut_end = (date.today() + timedelta(days=12)).isoformat()
    receipts = []
    for _ in range(3):
        resp = await client.post(
            "/customers/CUST001/mail-hold",
            headers=hdrs,
            json={"start_date": fut_start, "end_date": fut_end},
        )
        assert resp.status_code == 200
        receipts.append(resp.json())
    assert len({r["receipt_id"] for r in receipts}) == 1
    holds = await core_store.backend.select_rows("mail_holds", where={"customer_id": "CUST001"})
    assert len(holds) == 1
