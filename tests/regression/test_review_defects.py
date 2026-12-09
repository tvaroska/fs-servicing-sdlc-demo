"""Regression suite for P1-P10 and C1-C2 against `bank/` + `specialists/` (Build Plan §7)."""

from __future__ import annotations

import asyncio
import inspect
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import bank.orchestrator.executor as orch_executor_mod
from bank.common.approval import issue_approval_token
from bank.common.ids import HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys
from bank.common.money import MoneyError, parse_money
from bank.common.store import InMemoryBackend, SqlBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.accounts import close_customer_account, open_new_account
from bank.core.mutations import CoreRuleError
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.register_agents import register_all_internal_agents
from specialists.address_change.address_check import (
    USPS_BASE_URL,
    UspsVerifier,
)
from tests.conftest import (
    ScriptedLlm,
    call_tool_step,
    customer_headers,
    flatten_request_texts,
    running_servicing_stack,
    say_step,
)

# ---------------------------------------------------------------------------
# P1: Multi-turn conversation memory across turns via Channel -> Orchestrator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_multiturn_session_retains_turn1_context_on_turn2(tmp_path: Path) -> None:
    """P1: Turn 2 over the same conversation_id sees Turn 1 user text in LLM contents."""
    llm = ScriptedLlm(
        [
            say_step("Got your start date of 2026-04-01. What end date would you like?"),
            say_step("Thanks, I see both 2026-04-01 and 2026-04-15."),
        ]
    )
    async with running_servicing_stack(tmp_path, llm=llm) as stack:
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        assert created.status_code == 200
        conv_id = created.json()["conversation_id"]

        r1 = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "I'd like to hold my mail starting 2026-04-01"},
            headers=headers,
        )
        assert r1.status_code == 200

        r2 = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "Until 2026-04-15"},
            headers=headers,
        )
        assert r2.status_code == 200

        assert len(llm.requests) == 2
        turn2_history = flatten_request_texts(llm.requests[1])
        assert "2026-04-01" in turn2_history
        assert "2026-04-15" in turn2_history


# ---------------------------------------------------------------------------
# P2: Tool schemas omit identity; Core refuses another customer's account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_tool_schemas_have_no_identity_and_core_refuses_other_customer_account(
    tmp_path: Path,
) -> None:
    """P2: ServicingToolset exposes zero identity fields and Core blocks cross-customer access."""
    llm = ScriptedLlm(
        [
            call_tool_step(
                "close_account",
                {
                    "customer_id": "CUST002",
                    "account": "ACC-2001",
                    "reason": "voluntary",
                },
            ),
            say_step("Queued."),
        ]
    )
    async with running_servicing_stack(tmp_path, llm=llm) as stack:
        toolset = stack.orchestrator_app.state.toolset
        tools = await toolset.get_tools()
        assert len(tools) >= 4

        forbidden = {"customer_id", "identity", "identity_token", "user_id", "sub"}
        for tool in tools:
            decl = tool._get_declaration()
            if decl and decl.parameters and decl.parameters.properties:
                leaked = set(decl.parameters.properties.keys()) & forbidden
                assert not leaked, f"Tool {tool.name} leaked identity params: {leaked}"

        # Direct Core check: CUST001 attempting to close CUST002's ACC-2001 is refused & audited
        appr_tok = issue_approval_token(
            aud="close_account",
            sub="CUST001",
            act="close_account",
            values={"account_id": "ACC-2001", "reason": "Unauthorized close"},
            steps=[{"type": "consent", "at": "2026-03-16T00:00:00Z"}],
            policy_hash="sha256:test",
            request_id="req_p2",
        )
        with pytest.raises(CoreRuleError) as exc_info:
            await close_customer_account(
                stack.core_store,
                customer_id="CUST001",
                account_id="ACC-2001",
                reason="Unauthorized close",
                approval_token=appr_tok,
                agent_name="close_account",
                request_id="req_p2",
            )
        assert exc_info.value.code == "account_not_owned_or_missing"

        events = await stack.records_store.backend.select_rows(
            "events", where={"request_id": "req_p2"}
        )
        assert any(e["type"] == "blocked_attempt" for e in events)

        # End-to-end via Channel -> Orchestrator: LLM-injected customer_id/ACC-2001 is refused
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        conv_id = created.json()["conversation_id"]
        resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "Close account ACC-2001"},
            headers=headers,
        )
        body = resp.json()
        assert body["status"] == "failed"


# ---------------------------------------------------------------------------
# P3: Form data cannot override signed customer identity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_form_submission_cannot_override_identity(tmp_path: Path) -> None:
    """P3: Form mode strips `customer_id` from form_data and binds to the signed token."""
    async with running_servicing_stack(tmp_path) as stack:
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        conv_id = created.json()["conversation_id"]

        # Attempt to override customer_id to CUST002 via form_data on close_account
        r_close_own = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={
                "mode": "form",
                "skill": "close_account",
                "form_data": {
                    "customer_id": "CUST002",
                    "account": "ACC-1001",
                    "payout_account": "ACC-1002",
                    "reason": "voluntary",
                },
            },
            headers=headers,
        )
        assert r_close_own.status_code == 200
        res_own = r_close_own.json()
        assert res_own["status"] == "input_required"
        card = res_own["approval_card"]
        assert card is not None
        approval_row = await stack.control_plane_store.backend.select_one(
            "approvals", where={"approval_id": card["approval_id"]}
        )
        assert approval_row is not None
        assert approval_row["customer_id"] == "CUST001"
        assert "customer_id" not in card["values"]

        # Attempt to close CUST002's ACC-2001 via form mode while signed in as CUST001
        created2 = await stack.channel_client.post("/conversations", headers=headers)
        conv_id2 = created2.json()["conversation_id"]
        r_close = await stack.channel_client.post(
            f"/conversations/{conv_id2}/messages",
            json={
                "mode": "form",
                "skill": "close_account",
                "form_data": {
                    "customer_id": "CUST002",
                    "account": "ACC-2001",
                    "reason": "voluntary",
                },
            },
            headers=headers,
        )
        assert r_close.status_code == 200
        assert r_close.json()["status"] == "failed"


# ---------------------------------------------------------------------------
# P4: Validation errors reach the customer (never bare "error")
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p4_validation_error_reaches_customer_on_120_day_mail_hold(
    tmp_path: Path,
) -> None:
    """P4: A 120-day mail hold is refused with the specialist's specific validation reason."""
    start_dt = (date.today() + timedelta(days=7)).isoformat()
    end_dt = (date.today() + timedelta(days=127)).isoformat()
    llm = ScriptedLlm(
        [
            call_tool_step(
                "mail_hold",
                {
                    "start_date": start_dt,
                    "end_date": end_dt,
                    "reason": "Extended travel",
                },
            ),
            say_step("Queued mail hold."),
        ]
    )
    async with running_servicing_stack(tmp_path, llm=llm) as stack:
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        conv_id = created.json()["conversation_id"]

        resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": f"Hold my mail from {start_dt} to {end_dt}"},
            headers=headers,
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["status"] == "failed"
        assert "cannot exceed 90 days" in result["response"]
        assert result["response"].strip().lower() != "error"


# ---------------------------------------------------------------------------
# P5: A specialist crash or bad input is a failure (never "Request processed")
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p5_specialist_crash_or_bad_input_returns_failed_not_processed(
    tmp_path: Path,
) -> None:
    """P5: Invalid specialist input or a JSON-RPC -32603 crash surfaces status='failed'."""
    crash_app = FastAPI()

    @crash_app.post("/")
    async def _crash_rpc(request: Request) -> JSONResponse:
        body = await request.json()
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": body.get("id", "1"),
                "error": {"code": -32603, "message": "Simulated specialist crash"},
            }
        )

    llm = ScriptedLlm(
        [
            call_tool_step(
                "address_change",
                {"street": "742 Evergreen Terrace", "city": "Springfield", "state": "IL"},
            ),
            say_step("Queued."),
        ]
    )
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=crash_app), base_url="http://address-change"
        ) as crash_client,
        running_servicing_stack(
            tmp_path,
            llm=llm,
            extra_specialists={"address_change": crash_client},
        ) as stack,
    ):
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        conv_id = created.json()["conversation_id"]

        resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "Change my address"},
            headers=headers,
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["status"] == "failed"
        assert "Request processed" not in result["response"]
        assert "Simulated specialist crash" in result["response"]


# ---------------------------------------------------------------------------
# P6: Core and close_account refuse a nonexistent or unowned account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p6_core_and_close_account_refuse_nonexistent_or_unowned_account(
    tmp_path: Path,
) -> None:
    """P6: Nonexistent (`NOT-A-REAL-ACCOUNT`) and unowned (`ACC-2001`) accounts are refused."""
    llm = ScriptedLlm(
        [
            call_tool_step(
                "close_account",
                {"account": "NOT-A-REAL-ACCOUNT", "reason": "voluntary"},
            ),
            say_step("Queued."),
        ]
    )
    async with running_servicing_stack(tmp_path, llm=llm) as stack:
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        conv_id = created.json()["conversation_id"]

        resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "Close account NOT-A-REAL-ACCOUNT"},
            headers=headers,
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["status"] == "failed"
        assert not result.get("receipts")

        # Verify ACC-2001 in CoreStore is untouched
        acc_2001 = await stack.core_store.backend.select_one(
            "accounts", where={"account_id": "ACC-2001"}
        )
        assert acc_2001 is not None
        assert acc_2001["status"] == "open"


# ---------------------------------------------------------------------------
# P7: Money parser refuses NaN, inf, negatives, zero, and booleans
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_amount",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "Infinity",
        "-Infinity",
        -500,
        -0.01,
        0,
        0.0,
        "0",
        "-100.00",
        True,
        False,
    ],
)
@pytest.mark.asyncio
async def test_p7_money_parser_and_open_account_refuse_nan_inf_negatives_and_zero(
    bad_amount: Any,
    tmp_path: Path,
) -> None:
    """P7: `parse_money` and `open_new_account` reject NaN, Inf, <=0, and bool."""
    with pytest.raises(MoneyError):
        parse_money(bad_amount, allow_zero=False)

    async with running_servicing_stack(tmp_path) as stack:
        with pytest.raises(CoreRuleError):
            await open_new_account(
                stack.core_store,
                customer_id="CUST001",
                account_type="savings",
                initial_deposit=bad_amount,
                approval_token=None,
                agent_name="open_account",
                request_id="req_p7",
            )


# ---------------------------------------------------------------------------
# P8: No stale approval card after approval completion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p8_approval_card_cleared_on_subsequent_turn_after_approval(
    tmp_path: Path,
) -> None:
    """P8: After an approval completes, a follow-up chat turn has `approval_card is None`."""
    llm = ScriptedLlm(
        [
            call_tool_step(
                "address_change",
                {
                    "street": "742 Evergreen Terrace",
                    "city": "Springfield",
                    "state": "IL",
                    "zip_code": "62704",
                },
            ),
            say_step("Queued address change."),
            say_step("You're welcome! Let me know if you need anything else."),
        ]
    )
    async with running_servicing_stack(tmp_path, llm=llm) as stack:
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        conv_id = created.json()["conversation_id"]

        # Turn 1: triggers address_change prepare -> follow-up question
        r1 = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "Update my address to 742 Evergreen Terrace, Springfield, IL 62704"},
            headers=headers,
        )
        assert r1.status_code == 200
        res1 = r1.json()
        assert res1["status"] == "input_required"

        # Turn 1b: answer follow-up -> awaiting_approval with approval_card
        r1b = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "No apartment, keep the PO Box"},
            headers=headers,
        )
        assert r1b.status_code == 200
        res1b = r1b.json()
        assert res1b["status"] == "input_required"
        card = res1b["approval_card"]
        assert card is not None
        approval_id = card["approval_id"]

        # Customer consents and completes OTP via Channel
        consent_resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/consent",
            json={
                "approval_id": approval_id,
                "decision": "approve",
                "values_hash": card["values_hash"],
            },
            headers=headers,
        )
        assert consent_resp.status_code == 200

        from tests.conftest import read_latest_phone_otp

        otp_code = await read_latest_phone_otp(stack.phone_client)

        otp_resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/otp",
            json={"approval_id": approval_id, "code": otp_code},
            headers=headers,
        )
        assert otp_resp.status_code == 200
        assert otp_resp.json()["verified"] is True

        # Follow-up turn: customer says "Thanks, that's all" -> no stale approval_card
        r2 = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "Thanks, that's all"},
            headers=headers,
        )
        assert r2.status_code == 200
        res2 = r2.json()
        assert res2["status"] == "completed"
        assert res2.get("approval_card") is None
        assert res2.get("approval_form") is None


# ---------------------------------------------------------------------------
# P9: An LLM timeout produces a structured failure message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p9_llm_timeout_returns_structured_failure_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P9: When `runner.run_async` exceeds `LLM_TIMEOUT`, Orchestrator returns `llm_timeout`."""
    monkeypatch.setattr(orch_executor_mod, "LLM_TIMEOUT", 0.05)
    slow_llm = ScriptedLlm([say_step("Too slow")], delay=0.30)

    async with running_servicing_stack(tmp_path, llm=slow_llm) as stack:
        headers = customer_headers("CUST001")
        created = await stack.channel_client.post("/conversations", headers=headers)
        conv_id = created.json()["conversation_id"]

        resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            json={"message": "Hello"},
            headers=headers,
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["status"] == "failed"
        assert result["code"] == "llm_timeout"
        assert "timed out" in result["response"].lower()


# ---------------------------------------------------------------------------
# P10: Tools are async coroutines and overlap concurrently
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p10_servicing_tools_are_async_and_overlap_concurrently(
    tmp_path: Path,
) -> None:
    """P10: `ServicingToolset` tools are async and concurrent specialist calls overlap."""
    slow_app = FastAPI()
    both_entered = asyncio.Event()
    in_flight = 0

    @slow_app.post("/")
    async def _slow_specialist(request: Request) -> JSONResponse:
        nonlocal in_flight
        body = await request.json()
        in_flight += 1
        if in_flight >= 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.5)
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": body.get("id", "1"),
                "result": {
                    "task": {
                        "id": "task_slow",
                        "contextId": "ctx_slow",
                        "status": {"state": "TASK_STATE_INPUT_REQUIRED"},
                        "artifacts": [
                            {
                                "artifactId": "art_slow",
                                "name": "service_result",
                                "parts": [
                                    {
                                        "data": {
                                            "status": "input_required",
                                            "question": "Confirm hold dates?",
                                        }
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
        )

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=slow_app), base_url="http://mail-hold"
        ) as slow_client,
        running_servicing_stack(
            tmp_path,
            extra_specialists={"mail_hold": slow_client},
        ) as stack,
    ):
        toolset = stack.orchestrator_app.state.toolset
        tools = await toolset.get_tools()
        for tool in tools:
            assert inspect.iscoroutinefunction(tool.run_async)
            func = getattr(tool, "func", None)
            if func is not None:
                assert inspect.iscoroutinefunction(func)

        headers = customer_headers("CUST001")
        c1 = (await stack.channel_client.post("/conversations", headers=headers)).json()[
            "conversation_id"
        ]
        c2 = (await stack.channel_client.post("/conversations", headers=headers)).json()[
            "conversation_id"
        ]
        payload = {
            "mode": "form",
            "skill": "mail_hold",
            "form_data": {
                "start_date": "2026-05-01",
                "end_date": "2026-05-10",
                "reason": "Overlap check",
            },
        }
        r1, r2 = await asyncio.gather(
            stack.channel_client.post(
                f"/conversations/{c1}/messages", json=payload, headers=headers
            ),
            stack.channel_client.post(
                f"/conversations/{c2}/messages", json=payload, headers=headers
            ),
        )
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert both_entered.is_set()
        assert r1.json()["status"] == "input_required"
        assert r2.json()["status"] == "input_required"


# ---------------------------------------------------------------------------
# C1: USPS host (`https://apis.usps.com`) and parameter rules in address_change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1_usps_base_url_and_city_state_or_zip_parameter_rule() -> None:
    """C1: `USPS_BASE_URL` is `https://apis.usps.com` and street-only lookup is refused locally."""
    assert USPS_BASE_URL == "https://apis.usps.com"

    # Street-only (missing both city+state and zip_code) must fail locally without HTTP call
    called = False

    async def _forbidden_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"address": {"streetAddress": "742 EVERGREEN TER"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_forbidden_handler)) as mock_http:
        verifier = UspsVerifier(http_client=mock_http)
        res_street_only = await verifier.verify(
            street="742 Evergreen Terrace",
            city="",
            state="",
            zip_code="",
        )
        assert res_street_only.valid is False
        assert called is False

        res_city_only = await verifier.verify(
            street="742 Evergreen Terrace",
            city="Springfield",
            state="",
            zip_code="",
        )
        assert res_city_only.valid is False
        assert called is False

        # Providing zip_code alone with street satisfies `(city and state) or zip_code`
        res_with_zip = await verifier.verify(
            street="742 Evergreen Terrace",
            city="",
            state="",
            zip_code="62704",
        )
        assert res_with_zip.valid is True
        assert called is True


# ---------------------------------------------------------------------------
# C2: Catalog survives a Control Plane restart (SqlBackend + deploy registration)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c2_catalog_survives_control_plane_restart_with_sqlite(tmp_path: Path) -> None:
    """C2: Specialists registered via `register_agents.py` persist across Control Plane restarts."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'control_plane.db'}"
    from tests.conftest import make_asgi_cp_client

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    _, cp_client_tmp = await make_asgi_cp_client()
    rec_app = create_records_app(store=rec_store, control_plane_client=cp_client_tmp)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        # Instance 1: unseeded registration defaults to pending (no auto-approve)
        store1 = ControlPlaneStore(
            backend=SqlBackend(CONTROL_PLANE_METADATA, db_url),
            records_client=rec_client,
        )
        await store1.initialize()
        unreviewed = await register_all_internal_agents(store1)
        assert all(r["status"] == "pending" for r in unreviewed)

        # Deployer-signed baseline approves internal agents (`reviewed_by="deployer"`)
        registered = await register_all_internal_agents(store1, apply_baseline=True)
        assert len(registered) == 4
        assert all(
            r["status"] == "approved"
            and r["reviewed_by"] == "deployer"
            and r["second_approved_by"] is None
            for r in registered
        )
        await store1.close()

        # Instance 2: brand-new ControlPlaneStore + FastAPI app over the same SQLite file
        store2 = ControlPlaneStore(
            backend=SqlBackend(CONTROL_PLANE_METADATA, db_url),
            records_client=rec_client,
        )
        await store2.initialize()
        try:
            app2 = create_control_plane_app(store=store2)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app2), base_url="http://control-plane"
            ) as client2:
                resp = await client2.get(
                    "/catalog/approved",
                    headers={HEADER_SERVICE_KEY: load_service_keys()["orchestrator"]},
                )
                assert resp.status_code == 200
                agents = resp.json()["agents"]
                names = {a["name"] for a in agents}
                assert names == {
                    "address_change",
                    "mail_hold",
                    "open_account",
                    "close_account",
                }
                assert all(a["status"] == "approved" for a in agents)
        finally:
            await store2.close()
