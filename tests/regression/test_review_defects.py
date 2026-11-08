"""Regression suite for the 10 review defects (P1-P10) and 2 code-verified defects (C1-C2).

Implements the exact table in design/build-plan.md section 7:
- Fixed in Pass A (must pass): P6, P7, C1.
- Fixed in Pass B (marked @pytest.mark.xfail(strict=True) in Pass A):
  P1, P2, P3, P4, P5, P8, P9, P10, C2.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

import httpx
import pytest

import agents.command.a2a_executor as executor_mod
import agents.command.agent as cmd_mod
import agents.common.config as config_mod
from agents.address_change.enrichment import enrich_address
from agents.close_account.agent import execute as close_account_execute
from agents.new_account.agent import execute as new_account_execute
from agents.registry.server import _agents as registry_agents
from agents.registry.server import app as registry_app
from tests.regression._probe_reference import (
    BridgeTransport,
    ScriptedLlm,
    build_seeded_discovery,
    call,
    chat,
    form,
    fresh_gateway,
    last_is_function_response,
    text,
)


@pytest.fixture
def probe_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Wire the in-process Gateway -> Command Agent -> Specialists harness cleanly."""
    outbound: list[dict[str, Any]] = []
    real_client = httpx.Client
    monkeypatch.setattr(
        cmd_mod.httpx,
        "Client",
        lambda *_a, **_k: real_client(transport=BridgeTransport(outbound)),
    )
    llm = ScriptedLlm()
    llm.seen.clear()
    monkeypatch.setattr(cmd_mod.root_agent, "model", llm)
    monkeypatch.setattr(cmd_mod.root_agent, "tools", [])
    discovery = build_seeded_discovery()
    monkeypatch.setattr(cmd_mod, "_discovery", discovery)
    return {
        "llm": llm,
        "outbound": outbound,
        "discovery": discovery,
    }


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: Gateway clears completed task_id so turn 2 starts a fresh ADK session. "
        "Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_p1_multiturn_chat_retains_previous_turn(probe_env: dict[str, Any]) -> None:
    """P1: Send turn 1 and turn 2 with the returned task_id; assert turn 2 sees turn 1."""
    llm: ScriptedLlm = probe_env["llm"]
    llm.handler = lambda _req: text("Sure - what is the new street address and effective date?")
    async with fresh_gateway() as gw:
        r1 = await chat(gw, "I need to change my address")
        llm.handler = lambda _req: text("(turn-2 reply)")
        await chat(
            gw,
            "742 Evergreen Ter, Springfield, IL 62704, effective 2026-03-01",
            task_id=r1["task_id"],
        )

    assert len(llm.seen[-1]) >= 2
    assert "I need to change my address" in llm.seen[-1]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P2: customer_id is in LLM tool signature and model-chosen CUST002 reaches "
        "specialist. Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_p2_model_picks_customer(probe_env: dict[str, Any]) -> None:
    """P2: Logged in as CUST001, scripted model calls tool with customer_id='CUST002'."""
    llm: ScriptedLlm = probe_env["llm"]
    outbound: list[dict[str, Any]] = probe_env["outbound"]
    discovery = probe_env["discovery"]

    def handler(req: Any) -> Any:
        if last_is_function_response(req):
            return text("done")
        return call(
            "address_change",
            {
                "customer_id": "CUST002",
                "street": "1 Attacker Way",
                "city": "Gotham",
                "state": "NJ",
                "zip_code": "07001",
                "effective_date": "2026-03-01",
            },
        )

    llm.handler = handler
    async with fresh_gateway() as gw:
        await chat(
            gw,
            "Please update the address for customer CUST002 to 1 Attacker Way, Gotham NJ 07001",
        )

    tool = next(
        t for t in cmd_mod.build_agent_tools(discovery) if t.__name__ == "address_change"
    )
    sig = inspect.signature(tool)
    assert "customer_id" not in sig.parameters
    assert outbound[-1]["payload"]["customer_id"] == "CUST001"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3: _handle_form merges form_data after customer_id, allowing form override. "
        "Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_p3_form_overrides_identity(probe_env: dict[str, Any]) -> None:
    """P3: Submit form_data containing customer_id='CUST002' as CUST001."""
    outbound: list[dict[str, Any]] = probe_env["outbound"]
    async with fresh_gateway() as gw:
        await form(
            gw,
            "close_account",
            {
                "customer_id": "CUST002",
                "account_id": "ACC-2001",
                "reason": "voluntary",
            },
        )

    assert outbound[-1]["payload"]["customer_id"] == "CUST001"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P4: _handle_form falls back to result['status'] == 'error' instead of errors list. "
        "Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_p4_validation_errors_surface_message(probe_env: dict[str, Any]) -> None:
    """P4: Submit a 120-day mail hold via form; assert user sees the 90-day limit message."""
    del probe_env
    async with fresh_gateway() as gw:
        r = await form(
            gw,
            "mail_hold",
            {
                "start_date": "2026-03-01",
                "end_date": "2026-06-29",
                "address": "742 Evergreen Ter",
            },
        )

    assert r.get("response") != "error"
    assert "cannot exceed 90 days" in r.get("response", "")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P5: _send_a2a ignores JSON-RPC error and returns 'Request processed'. "
        "Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_p5_specialist_crash_reports_failure(probe_env: dict[str, Any]) -> None:
    """P5: Send city=5 to Address Change so specialist throws; assert failure reported."""
    del probe_env
    async with fresh_gateway() as gw:
        r = await form(
            gw,
            "address_change",
            {
                "street": "1 Main St",
                "city": 5,
                "effective_date": "2026-03-01",
            },
        )

    assert "Request processed" not in r.get("response", "")
    assert r.get("status") == "failed"


def test_p6_close_nonexistent_or_unowned_account_refused() -> None:
    """P6 (Fixed in Pass A): Closing nonexistent or another customer's account is refused."""
    res_missing = close_account_execute(
        {
            "customer_id": "CUST001",
            "account_id": "NOT-A-REAL-ACCOUNT",
            "reason": "voluntary",
        }
    )
    assert res_missing["status"] == "error"
    assert "confirmation_id" not in res_missing

    res_other_owner = close_account_execute(
        {
            "customer_id": "CUST001",
            "account_id": "ACC-2001",
            "reason": "voluntary",
        }
    )
    assert res_other_owner["status"] == "error"
    assert "confirmation_id" not in res_other_owner


@pytest.mark.parametrize("bad_deposit", ["nan", "inf", "-inf", -1, True])
def test_p7_nan_inf_negative_deposit_refused(bad_deposit: Any) -> None:
    """P7 (Fixed in Pass A): Open New Account refuses NaN, Infinity, negative, and bool."""
    res = new_account_execute(
        {
            "customer_id": "CUST001",
            "account_type": "checking",
            "initial_deposit": bad_deposit,
        }
    )
    assert res["status"] == "error"
    assert "account_number" not in res


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P8: pending_approval remains in ADK session state after form approval. "
        "Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_p8_approval_card_cleared_after_approval(probe_env: dict[str, Any]) -> None:
    """P8: Trigger high-risk tool in turn 1, approve via form, chat in turn 2 on same task_id."""
    llm: ScriptedLlm = probe_env["llm"]
    state = {"phase": 1}

    def handler(req: Any) -> Any:
        if state["phase"] == 1:
            if last_is_function_response(req):
                return text("Please review and approve the closure.")
            return call(
                "close_account",
                {
                    "customer_id": "CUST001",
                    "account_id": "ACC-1001",
                    "reason": "voluntary",
                },
            )
        return text("You're welcome - anything else?")

    llm.handler = handler
    async with fresh_gateway() as gw:
        r1 = await chat(gw, "Close my checking account ACC-1001, I no longer need it")
        assert r1.get("approval_form") is not None
        await form(
            gw,
            "close_account",
            {"account_id": "ACC-1001", "reason": "voluntary"},
        )
        state["phase"] = 2
        r2 = await chat(gw, "Thanks, that's all", task_id=r1["task_id"])

    assert r2.get("approval_form") is None


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P9: LLM timeout is caught and returns status='completed' with empty response ''. "
        "Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_p9_llm_timeout_returns_failure(
    probe_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """P9: Slow scripted model exceeding LLM_TIMEOUT should fail with a non-empty message."""
    del probe_env
    monkeypatch.setattr(executor_mod, "LLM_TIMEOUT", 0.1)

    class SlowLlm(ScriptedLlm):
        async def generate_content_async(
            self, llm_request: Any, stream: bool = False
        ) -> AsyncGenerator[Any, None]:
            del llm_request, stream
            await asyncio.sleep(0.5)
            yield text("late")

    monkeypatch.setattr(cmd_mod.root_agent, "model", SlowLlm())
    async with fresh_gateway() as gw:
        r = await chat(gw, "hello")

    assert r.get("response", "") != ""
    assert r.get("status") == "failed"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P10: _make_agent_tool builds sync tool functions using sync httpx.Client on the "
        "event loop. Fixed in Pass B."
    ),
)
def test_p10_tool_http_calls_do_not_block_event_loop() -> None:
    """P10: Tool functions built from discovery must be async coroutines."""
    discovery = build_seeded_discovery()
    tools = cmd_mod.build_agent_tools(discovery)
    assert len(tools) > 0
    for tool_fn in tools:
        assert inspect.iscoroutinefunction(tool_fn)


@pytest.mark.asyncio
async def test_c1_usps_default_host_and_parameter_rules() -> None:
    """C1 (Fixed in Pass A): USPS_BASE_URL is https://apis.usps.com and street-only refused."""
    assert config_mod.USPS_BASE_URL == "https://apis.usps.com"

    with patch("agents.address_change.enrichment.httpx.AsyncClient") as mock_http:
        res = await enrich_address(
            street="742 Evergreen Ter",
            city="",
            state="",
            zip_code="",
        )
        assert res["enriched"] is False
        reason_lower = res.get("reason", "").lower()
        assert "city and state" in reason_lower or "zip_code" in reason_lower
        mock_http.assert_not_called()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "C2: Heartbeat after registry restart returns 404 and agent never re-registers. "
        "Fixed in Pass B."
    ),
)
@pytest.mark.asyncio
async def test_c2_agent_re_registers_after_registry_restart() -> None:
    """C2: Clear registry map, send heartbeat, and assert specialist is listed again."""
    from agents.address_change.server import AGENT_CARD as ADDR_CARD

    registry_agents.clear()
    transport = httpx.ASGITransport(app=registry_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://registry") as client:
        reg_resp = await client.post("/agents/register", json=ADDR_CARD)
        assert reg_resp.status_code == 200

        # Simulate registry restart wiping in-memory state
        registry_agents.clear()

        # Specialist sends its periodic heartbeat
        await client.post(f"/agents/{ADDR_CARD['name']}/heartbeat")

        list_resp = await client.get("/agents")
        names = [a["name"] for a in list_resp.json()]
        assert ADDR_CARD["name"] in names
