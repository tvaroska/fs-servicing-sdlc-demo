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
from bank.control_plane.catalog import suspend_catalog_agent
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.orchestrator.templates import (
    format_insufficient_funds_prompt,
    format_otp_lockout,
    format_otp_retry,
    format_policy_stop,
    format_receipt_confirmation,
)
from bank.orchestrator.toolset import FORBIDDEN_TOOL_PARAMS, ServicingToolset
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.register_agents import apply_baseline_to_store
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
    sanc_msg = format_policy_stop(
        "sanctions_review", ["applicant matched sanctions screening list"]
    )
    assert "sanction" not in sanc_msg.lower()
    assert "banking specialist will review" in sanc_msg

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
            cp_store.records_client = rec_client
            await cp_store.initialize()
            await apply_baseline_to_store(
                cp_store, internal_cards=[ADDR_CARD, HOLD_CARD, CLOSE_CARD]
            )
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
                toolset = ServicingToolset(
                    control_plane_client=cp_client,
                    core_client=core_client,
                    records_client=rec_client,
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

                close_fn = tool_by_name["close_account"].func
                close_sig = inspect.signature(close_fn)
                acc_annotation = close_sig.parameters["account"].annotation
                assert set(get_args(acc_annotation)) == {
                    "checking ending 1001",
                    "savings ending 1002",
                }

                find_fn = tool_by_name["find_account"].func
                res_own = await find_fn("my checking account", tool_context=ro_ctx)
                assert res_own["found"] is True
                assert res_own["handle"] == "checking ending 1001"

                res_other = await find_fn("Maria's account ACC-2001", tool_context=ro_ctx)
                assert res_other["found"] is False
                res_wrong_last4 = await find_fn("checking ending 9999", tool_context=ro_ctx)
                assert res_wrong_last4["found"] is False
                tl = await rec_store.get_request_timeline("req_ts_1", viewer_role="auditor")
                blocked = [e for e in tl["events"] if e["type"] == "blocked_attempt"]
                assert len(blocked) == 2
                assert blocked[0]["data"]["reason"] == "account_lookup_not_owned_by_customer"

                # Maria (`CUST002`, `ACC-2001`) can look up her own `checking 2001`
                maria_ctx = MagicMock()
                maria_ctx.state = {
                    "customer_id": "CUST002",
                    "identity_token": issue_identity_token("CUST002", "customer"),
                    "request_id": "req_ts_maria",
                    "conversation_id": "conv_ts_maria",
                }
                maria_tools: dict[str, Any] = {
                    t.name: t for t in await toolset.get_tools(maria_ctx)
                }
                res_maria = await maria_tools["find_account"].func(
                    "checking 2001", tool_context=maria_ctx
                )
                assert res_maria == {
                    "found": True,
                    "handle": "checking ending 2001",
                    "type": "checking",
                }

                # Bob (`CUST003`, `ACC-3002` & `ACC-3003`) requires last4 to disambiguate savings
                bob_ctx = MagicMock()
                bob_ctx.state = {
                    "customer_id": "CUST003",
                    "identity_token": issue_identity_token("CUST003", "customer"),
                    "request_id": "req_ts_bob",
                    "conversation_id": "conv_ts_bob",
                }
                bob_tools: dict[str, Any] = {t.name: t for t in await toolset.get_tools(bob_ctx)}
                res_bob_ambig = await bob_tools["find_account"].func(
                    "savings", tool_context=bob_ctx
                )
                assert res_bob_ambig["found"] is False
                res_bob_exact = await bob_tools["find_account"].func(
                    "savings ending 3003", tool_context=bob_ctx
                )
                assert res_bob_exact["found"] is True
                assert res_bob_exact["handle"] == "savings ending 3003"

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
        backend = SqlBackend(CHANNEL_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'channel.db'}")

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

        r_maria = await client.get(
            f"/conversations/{conv_id}/updates",
            headers={HEADER_IDENTITY: maria_tok},
        )
        assert r_maria.status_code == 403
        assert r_maria.json()["code"] == "customer_scope_mismatch"

        await store.touch_conversation(conv_id, now=1_000_000)
        r_expired = await client.get(
            f"/conversations/{conv_id}/updates",
            headers={HEADER_IDENTITY: john_tok},
        )
        assert r_expired.status_code == 410
        assert r_expired.json()["code"] == "conversation_expired"

    await store.close()
