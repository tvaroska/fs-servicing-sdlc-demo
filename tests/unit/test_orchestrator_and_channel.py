"""Unit tests for `bank.orchestrator` (`ServicingToolset`, `templates`) and `bank.channel`."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, get_args
from unittest.mock import MagicMock

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.catalog import seed_catalog_approval, suspend_catalog_agent
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.store import CORE_METADATA, CoreStore
from bank.orchestrator.templates import (
    format_insufficient_funds_prompt,
    format_otp_lockout,
    format_otp_retry,
    format_policy_stop,
    format_receipt_confirmation,
)
from bank.orchestrator.toolset import FORBIDDEN_TOOL_PARAMS, ServicingToolset
from bank.records.store import RECORDS_METADATA, RecordsStore
from specialists.address_change.server import AGENT_CARD as ADDR_CARD
from specialists.close_account.server import AGENT_CARD as CLOSE_CARD
from specialists.mail_hold.server import AGENT_CARD as HOLD_CARD


def test_deterministic_templates() -> None:
    assert format_otp_retry(2) == "That code didn't match. 2 tries left."
    assert format_otp_retry(1) == "That code didn't match. 1 try left."
    assert "Too many incorrect" in format_otp_lockout()
    assert (
        format_insufficient_funds_prompt(
            available_balance="3400.00",
            account_handle="checking ending 2001",
            suggested_amount="750.00",
        )
        == "You have $3,400.00 in checking ending 2001. Did you mean $750.00?"
    )
    assert "fraud review case" in format_policy_stop("fraud_case", ["closure reason is fraud"])
    assert "compliance review" in format_policy_stop("sanctions_review")

    rcpt_msg = format_receipt_confirmation(
        {
            "receipt_id": "rcpt_123",
            "action": "mail_hold",
            "after": {
                "active_mail_hold": {
                    "start_date": "2026-03-16",
                    "end_date": "2026-04-15",
                    "days": 30,
                }
            },
        }
    )
    assert "2026-03-16" in rcpt_msg
    assert "rcpt_123" in rcpt_msg


@pytest.mark.asyncio
async def test_toolset_schemas_have_no_identity_and_bind_customer_handles(tmp_path: Path) -> None:
    """Build Plan §4.1 & §9 (G1): tool schemas have no customer_id and use Literal handles."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_store=rec_store,
    )
    await cp_store.initialize()
    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_store=rec_store,
        control_plane_store=cp_store,
    )
    await core_store.initialize(seed=True)

    await seed_catalog_approval(
        cp_store, card=ADDR_CARD, image_digest="sha256:addr"
    )
    await seed_catalog_approval(
        cp_store, card=HOLD_CARD, image_digest="sha256:hold"
    )
    await seed_catalog_approval(
        cp_store, card=CLOSE_CARD, image_digest="sha256:close"
    )

    toolset = ServicingToolset(
        control_plane_store=cp_store,
        core_store=core_store,
        records_store=rec_store,
        cache_ttl_seconds=0.0,
    )
    ro_ctx = MagicMock()
    ro_ctx.state = {
        "customer_id": "CUST001",
        "identity_token": issue_identity_token("CUST001", "customer"),
        "request_id": "req_ts_1",
        "conversation_id": "conv_ts_1",
    }

    tools: list[Any] = await toolset.get_tools(ro_ctx)
    tool_by_name: dict[str, Any] = {t.name: t for t in tools}
    assert {"find_account", "address_change", "mail_hold", "close_account"} <= set(
        tool_by_name.keys()
    )

    for tool in tools:
        fn = tool.func
        assert inspect.iscoroutinefunction(fn)
        sig = inspect.signature(fn)
        for forbidden in FORBIDDEN_TOOL_PARAMS:
            assert forbidden not in sig.parameters

    # Verify close_account 'account' parameter is a Literal of John's own handles
    close_fn = tool_by_name["close_account"].func
    close_sig = inspect.signature(close_fn)
    acc_annotation = close_sig.parameters["account"].annotation
    assert set(get_args(acc_annotation)) == {"checking ending 1001", "savings ending 1002"}

    # Verify find_account resolves John's checking account and logs blocked_attempt on Maria's
    find_fn = tool_by_name["find_account"].func
    res_own = await find_fn("my checking account", tool_context=ro_ctx)
    assert res_own["found"] is True
    assert res_own["handle"] == "checking ending 1001"

    res_other = await find_fn("Maria's account ACC-2001", tool_context=ro_ctx)
    assert res_other["found"] is False
    tl = await rec_store.get_request_timeline("req_ts_1", viewer_role="auditor")
    blocked = [e for e in tl["events"] if e["type"] == "blocked_attempt"]
    assert len(blocked) == 1
    assert blocked[0]["data"]["reason"] == "account_lookup_not_owned_by_customer"

    # Suspend close_account -> disappears from toolset
    await suspend_catalog_agent(cp_store, name="close_account", staff_id="dana")
    tools_after = await toolset.get_tools(ro_ctx)
    assert "close_account" not in {t.name for t in tools_after}

    await core_store.close()
    await cp_store.close()
    await rec_store.close()


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_channel_conversation_ownership_and_idle_ttl(
    backend_kind: str, tmp_path: Path
) -> None:
    backend: StorageBackend
    if backend_kind == "memory":
        backend = InMemoryBackend(CHANNEL_METADATA)
    else:
        backend = SqlBackend(
            CHANNEL_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'channel.db'}"
        )

    store = ConversationStore(backend=backend, idle_ttl_seconds=1800)
    await store.initialize()
    app = create_channel_app(store=store)

    john_tok = issue_identity_token("CUST001", "customer")
    maria_tok = issue_identity_token("CUST002", "customer")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://channel"
    ) as client:
        r_create = await client.post("/conversations", headers={HEADER_IDENTITY: john_tok})
        assert r_create.status_code == 200
        conv_id = r_create.json()["conversation_id"]

        # Maria cannot read John's conversation
        r_maria = await client.get(
            f"/conversations/{conv_id}/updates",
            headers={HEADER_IDENTITY: maria_tok},
        )
        assert r_maria.status_code == 403
        assert r_maria.json()["code"] == "customer_scope_mismatch"

        # Backdate updated_at_epoch beyond 30-min TTL -> 410 conversation_expired
        await store.touch_conversation(conv_id, now=1_000_000)
        r_expired = await client.get(
            f"/conversations/{conv_id}/updates",
            headers={HEADER_IDENTITY: john_tok},
        )
        assert r_expired.status_code == 410
        assert r_expired.json()["code"] == "conversation_expired"

    await store.close()
