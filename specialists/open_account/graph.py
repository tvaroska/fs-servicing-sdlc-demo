"""LangGraph `StateGraph` for Open Account (`:8203`, Build Plan §3.8)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any, TypedDict

import httpx
import yaml
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.utils.runnable import RunnableCallable

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import load_agent_keys
from bank.common.money import MoneyError, format_money, parse_money
from bank.common.servicing import ServiceResult, ServicingPayload

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CORE_URL = "http://localhost:8020"
DEFAULT_SANCTIONS_PATH = REPO_ROOT / "config" / "sanctions.yaml"
DEFAULT_DISCLOSURE_PATH = REPO_ROOT / "config" / "disclosures" / "savings-v1.md"
DISCLOSURE_ID = "savings-v1"
MIN_OPENING_DEPOSIT = Decimal("25.00")


class OpenAccountState(TypedDict, total=False):
    mode: str
    values: dict[str, Any]
    identity_token: str | None
    approval_token: str | None
    request_id: str
    conversation_id: str
    task_id: str

    # Prepare intermediate state
    customer_id: str
    customer_name: str
    account_type: str
    deposit_str: str
    funding_account_id: str
    funding_handle: str
    available_balance: str
    sanctions_hit: bool
    disclosure_id: str
    disclosure_text: str

    # Execute intermediate state (checkpointed across verify_token -> fund -> open -> receipt)
    approved_values: dict[str, Any]
    funded: bool
    transfer_receipt: dict[str, Any]
    opened: bool
    open_receipt: dict[str, Any]

    # Output
    service_result: dict[str, Any]


def _dual_node(
    async_fn: Callable[[OpenAccountState], Coroutine[Any, Any, dict[str, Any]]],
) -> Any:
    """Wrap an async LangGraph node so both `graph.ainvoke` and `graph.invoke` work."""

    def _sync_fn(state: OpenAccountState) -> dict[str, Any]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(async_fn(state))

        def _run_in_thread() -> dict[str, Any]:
            return asyncio.run(async_fn(state))

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_run_in_thread).result()

    return RunnableCallable(_sync_fn, async_fn)


def _match_funding_account(
    accounts: list[dict[str, Any]],
    handle_or_id: str | None,
) -> dict[str, Any] | None:
    open_accounts = [a for a in accounts if a.get("status") == "open"]
    if not handle_or_id:
        checking = [a for a in open_accounts if a.get("type") == "checking"]
        return checking[0] if checking else (open_accounts[0] if open_accounts else None)

    target = handle_or_id.strip()
    lower = target.lower()
    for acc in open_accounts:
        acc_id = str(acc["account_id"])
        acc_type = str(acc["type"]).lower()
        last4 = acc_id[-4:]
        handle_str = f"{acc_type} ending {last4}"
        if target == acc_id or lower == handle_str or lower.endswith(last4):
            return acc
    return None


def build_open_account_graph(
    *,
    core_client: httpx.AsyncClient | None = None,
    core_url: str | None = None,
    sanctions_path: Path | None = None,
    disclosure_path: Path | None = None,
    checkpointer: InMemorySaver | None = None,
    fail_in_open_hook: Callable[[], None] | None = None,
) -> Any:
    """Build and compile the Open Account `StateGraph` with an `InMemorySaver` checkpointer."""
    resolved_core_url = (core_url or os.getenv("FS_CORE_URL") or DEFAULT_CORE_URL).rstrip("/")
    resolved_sanctions = sanctions_path or DEFAULT_SANCTIONS_PATH
    resolved_disclosure = disclosure_path or DEFAULT_DISCLOSURE_PATH
    active_checkpointer = checkpointer if checkpointer is not None else InMemorySaver()

    def _agent_key() -> str:
        return str(load_agent_keys()["open_account"]["key"])

    async def _core_get(path: str, headers: dict[str, str]) -> httpx.Response:
        if core_client is not None:
            return await core_client.get(path, headers=headers)
        async with httpx.AsyncClient(base_url=resolved_core_url, timeout=10.0) as client:
            return await client.get(path, headers=headers)

    async def _core_post(
        path: str, headers: dict[str, str], payload: dict[str, Any]
    ) -> httpx.Response:
        if core_client is not None:
            return await core_client.post(path, headers=headers, json=payload)
        async with httpx.AsyncClient(base_url=resolved_core_url, timeout=10.0) as client:
            return await client.post(path, headers=headers, json=payload)

    def _route_mode(state: OpenAccountState) -> str:
        if state.get("mode") == "execute":
            return "verify_token"
        return "eligibility"

    async def eligibility_node(state: OpenAccountState) -> dict[str, Any]:
        identity_token = state.get("identity_token")
        request_id = str(state.get("request_id") or "req_open_prep")
        if not identity_token:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="missing_identity",
                    errors=["Missing customer identity token"],
                ).model_dump(mode="json")
            }
        try:
            claims = verify_identity_token(identity_token, expected_role="customer")
        except IdentityTokenError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="invalid_identity",
                    errors=[str(exc)],
                ).model_dump(mode="json")
            }

        values = dict(state.get("values") or {})
        account_type = str(values.get("account_type") or "savings").lower().strip()
        if account_type not in {"checking", "savings"}:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="invalid_account_type",
                    errors=[f"Unsupported account_type: {account_type!r}"],
                ).model_dump(mode="json")
            }

        raw_deposit = values.get("initial_deposit")
        try:
            deposit = parse_money(raw_deposit, allow_zero=False, field_name="initial_deposit")
        except MoneyError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="invalid_deposit",
                    errors=[str(exc)],
                ).model_dump(mode="json")
            }

        if deposit < MIN_OPENING_DEPOSIT:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="below_minimum_deposit",
                    errors=[f"Minimum opening deposit is ${MIN_OPENING_DEPOSIT:,.2f}"],
                ).model_dump(mode="json")
            }

        facts_resp = await _core_get(
            f"/customers/{claims.sub}/facts",
            headers={
                HEADER_AGENT_KEY: _agent_key(),
                HEADER_IDENTITY: identity_token,
                HEADER_REQUEST_ID: request_id,
            },
        )
        if facts_resp.status_code != 200:
            body = facts_resp.json()
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code=str(body.get("code") or "core_facts_failed"),
                    errors=[str(body.get("message") or "Unable to fetch customer facts")],
                ).model_dump(mode="json")
            }

        facts_data = facts_resp.json()
        accounts = list(facts_data.get("accounts") or [])
        raw_funding = str(
            values.get("funding_account") or values.get("funding_account_id") or ""
        ).strip()
        source = _match_funding_account(accounts, raw_funding or None)
        if source is None:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="funding_account_not_on_file",
                    errors=["Funding account is not an open account on file"],
                ).model_dump(mode="json")
            }

        source_id = str(source["account_id"])
        source_handle = f"{source['type']} ending {source_id[-4:]}"
        source_bal = parse_money(source["balance"], allow_zero=True, field_name="source_balance")

        if deposit > source_bal:
            suggested = (
                str((deposit / Decimal("10")).quantize(Decimal("0.01")))
                if (deposit / Decimal("10")) <= source_bal
                else None
            )
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="insufficient_funds",
                    errors=[
                        f"Initial deposit {format_money(deposit)} exceeds available "
                        f"balance {format_money(source_bal)} in {source_handle}"
                    ],
                    facts={
                        "available_balance": str(source_bal),
                        "requested_amount": str(deposit),
                        "suggested_amount": suggested,
                        "account_handle": source_handle,
                    },
                ).model_dump(mode="json")
            }

        customer_name = str(
            values.get("applicant_name") or facts_data.get("full_name") or claims.sub
        )
        return {
            "customer_id": claims.sub,
            "customer_name": customer_name,
            "account_type": account_type,
            "deposit_str": str(deposit),
            "funding_account_id": source_id,
            "funding_handle": source_handle,
            "available_balance": str(source_bal),
        }

    def _after_eligibility(state: OpenAccountState) -> str:
        if state.get("service_result"):
            return END
        return "sanctions"

    async def sanctions_node(state: OpenAccountState) -> dict[str, Any]:
        raw = (
            yaml.safe_load(resolved_sanctions.read_text(encoding="utf-8"))
            if resolved_sanctions.exists()
            else {}
        )
        sanctioned = {
            str(n).strip().lower() for n in (raw.get("sanctioned_names") or []) if str(n).strip()
        }
        candidate = str(state.get("customer_name") or "").strip().lower()
        values = dict(state.get("values") or {})
        override_name = str(values.get("applicant_name") or "").strip().lower()
        hit = bool(
            (candidate and candidate in sanctioned)
            or (override_name and override_name in sanctioned)
            or values.get("sanctions_hit") is True
        )
        return {"sanctions_hit": hit}

    async def disclosure_node(_state: OpenAccountState) -> dict[str, Any]:
        text = (
            resolved_disclosure.read_text(encoding="utf-8").strip()
            if resolved_disclosure.exists()
            else "Savings Account Disclosure (savings-v1): 3.75% APY, $25 minimum deposit."
        )
        return {
            "disclosure_id": DISCLOSURE_ID,
            "disclosure_text": text,
        }

    async def ready_node(state: OpenAccountState) -> dict[str, Any]:
        account_type = str(state["account_type"])
        deposit_str = str(state["deposit_str"])
        funding_id = str(state["funding_account_id"])
        funding_handle = str(state["funding_handle"])
        avail_bal = str(state["available_balance"])
        sanctions_hit = bool(state.get("sanctions_hit", False))
        disc_id = str(state.get("disclosure_id") or DISCLOSURE_ID)
        disc_text = str(state.get("disclosure_text") or "")

        res = ServiceResult(
            status="ready",
            values={
                "account_type": account_type,
                "initial_deposit": deposit_str,
                "funding_account_id": funding_id,
            },
            facts={
                "initial_deposit": deposit_str,
                "sanctions_hit": sanctions_hit,
                "funding_account_id": funding_id,
                "funding_handle": funding_handle,
                "available_balance": avail_bal,
                "disclosure_id": disc_id,
            },
            display={
                "summary": (
                    f"Open {account_type} account with {format_money(deposit_str)} "
                    f"funded from {funding_handle}"
                ),
                "disclosure_id": disc_id,
                "disclosure": disc_text,
            },
        )
        return {"service_result": res.model_dump(mode="json")}

    # --- Execute path: verify_token -> fund -> open -> receipt ---

    async def verify_token_node(state: OpenAccountState) -> dict[str, Any]:
        identity_token = state.get("identity_token")
        approval_token = state.get("approval_token")
        if not identity_token or not approval_token:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="missing_token",
                    errors=["Both identity_token and approval_token are required for execute"],
                ).model_dump(mode="json")
            }

        try:
            id_claims = verify_identity_token(identity_token, expected_role="customer")
        except IdentityTokenError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="invalid_identity",
                    errors=[str(exc)],
                ).model_dump(mode="json")
            }

        raw_values = dict(state.get("values") or {})
        account_type = str(raw_values.get("account_type") or "savings").lower().strip()
        try:
            deposit = parse_money(
                raw_values.get("initial_deposit"), allow_zero=False, field_name="initial_deposit"
            )
        except MoneyError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="invalid_deposit",
                    errors=[str(exc)],
                ).model_dump(mode="json")
            }

        funding_id = str(
            raw_values.get("funding_account_id") or raw_values.get("funding_account") or ""
        ).strip()
        approved_values: dict[str, Any] = {
            "account_type": account_type,
            "initial_deposit": str(deposit),
        }
        if funding_id:
            approved_values["funding_account_id"] = funding_id

        try:
            verify_approval_token(
                approval_token,
                expected_aud="open_account",
                expected_sub=id_claims.sub,
                expected_act="open_account",
                expected_values=approved_values,
            )
        except ApprovalTokenError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="invalid_approval_token",
                    errors=[str(exc)],
                ).model_dump(mode="json")
            }

        return {
            "customer_id": id_claims.sub,
            "account_type": account_type,
            "deposit_str": str(deposit),
            "funding_account_id": funding_id,
            "approved_values": approved_values,
        }

    def _after_verify_token(state: OpenAccountState) -> str:
        if state.get("service_result"):
            return END
        return "fund"

    async def fund_node(state: OpenAccountState) -> dict[str, Any]:
        if state.get("funded") and state.get("transfer_receipt"):
            return {}

        funding_id = str(state.get("funding_account_id") or "")
        if not funding_id:
            return {"funded": True, "transfer_receipt": {}}

        deposit_str = str(state["deposit_str"])
        approved_values = dict(state["approved_values"])
        identity_token = str(state["identity_token"])
        approval_token = str(state["approval_token"])
        request_id = str(state.get("request_id") or "req_open_exec")

        resp = await _core_post(
            f"/accounts/{funding_id}/transfer",
            headers={
                HEADER_AGENT_KEY: _agent_key(),
                HEADER_IDENTITY: identity_token,
                HEADER_APPROVAL: approval_token,
                HEADER_IDEMPOTENCY_STEP: "fund",
                HEADER_REQUEST_ID: request_id,
            },
            payload={
                "to_account_id": "NEW_ACCOUNT",
                "amount": deposit_str,
                "expected_action": "open_account",
                "approved_values": approved_values,
            },
        )
        if resp.status_code != 200:
            body = resp.json()
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code=str(body.get("code") or "fund_failed"),
                    errors=[str(body.get("message") or "Funding transfer failed")],
                ).model_dump(mode="json")
            }

        return {
            "funded": True,
            "transfer_receipt": resp.json(),
        }

    def _after_fund(state: OpenAccountState) -> str:
        if state.get("service_result"):
            return END
        return "open"

    async def open_node(state: OpenAccountState) -> dict[str, Any]:
        if fail_in_open_hook is not None:
            fail_in_open_hook()

        if state.get("opened") and state.get("open_receipt"):
            return {}

        account_type = str(state["account_type"])
        deposit_str = str(state["deposit_str"])
        funding_id = str(state.get("funding_account_id") or "")
        approved_values = dict(state["approved_values"])
        identity_token = str(state["identity_token"])
        approval_token = str(state["approval_token"])
        request_id = str(state.get("request_id") or "req_open_exec")

        resp = await _core_post(
            "/accounts/open",
            headers={
                HEADER_AGENT_KEY: _agent_key(),
                HEADER_IDENTITY: identity_token,
                HEADER_APPROVAL: approval_token,
                HEADER_IDEMPOTENCY_STEP: "open",
                HEADER_REQUEST_ID: request_id,
            },
            payload={
                "account_type": account_type,
                "initial_deposit": deposit_str,
                "funding_account_id": funding_id or None,
                "already_funded": bool(funding_id),
                "approved_values": approved_values,
            },
        )
        if resp.status_code != 200:
            body = resp.json()
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code=str(body.get("code") or "open_failed"),
                    errors=[str(body.get("message") or "Account creation failed")],
                ).model_dump(mode="json")
            }

        return {
            "opened": True,
            "open_receipt": resp.json(),
        }

    def _after_open(state: OpenAccountState) -> str:
        if state.get("service_result"):
            return END
        return "receipt"

    async def receipt_node(state: OpenAccountState) -> dict[str, Any]:
        open_rcpt = dict(state.get("open_receipt") or {})
        transfer_rcpt = dict(state.get("transfer_receipt") or {})
        approved_values = dict(state.get("approved_values") or {})

        if transfer_rcpt:
            before = dict(open_rcpt.get("before") or {})
            after = dict(open_rcpt.get("after") or {})
            t_before = dict(transfer_rcpt.get("before") or {})
            t_after = dict(transfer_rcpt.get("after") or {})
            if "from_account_id" in t_before:
                before["funding_account_id"] = t_before["from_account_id"]
                before["funding_balance"] = t_before.get("from_balance")
            if "from_account_id" in t_after:
                after["funding_account_id"] = t_after["from_account_id"]
                after["funding_balance"] = t_after.get("from_balance")
            open_rcpt["before"] = before
            open_rcpt["after"] = after

        res = ServiceResult(
            status="completed",
            values=approved_values,
            receipt=open_rcpt,
        )
        return {"service_result": res.model_dump(mode="json")}

    builder: StateGraph[OpenAccountState] = StateGraph(OpenAccountState)
    builder.add_node("eligibility", _dual_node(eligibility_node))
    builder.add_node("sanctions", _dual_node(sanctions_node))
    builder.add_node("disclosure", _dual_node(disclosure_node))
    builder.add_node("ready", _dual_node(ready_node))

    builder.add_node("verify_token", _dual_node(verify_token_node))
    builder.add_node("fund", _dual_node(fund_node))
    builder.add_node("open", _dual_node(open_node))
    builder.add_node("receipt", _dual_node(receipt_node))

    builder.add_conditional_edges(
        START,
        _route_mode,
        {
            "eligibility": "eligibility",
            "verify_token": "verify_token",
        },
    )
    builder.add_conditional_edges(
        "eligibility",
        _after_eligibility,
        {
            "sanctions": "sanctions",
            END: END,
        },
    )
    builder.add_edge("sanctions", "disclosure")
    builder.add_edge("disclosure", "ready")
    builder.add_edge("ready", END)

    builder.add_conditional_edges(
        "verify_token",
        _after_verify_token,
        {
            "fund": "fund",
            END: END,
        },
    )
    builder.add_conditional_edges(
        "fund",
        _after_fund,
        {
            "open": "open",
            END: END,
        },
    )
    builder.add_conditional_edges(
        "open",
        _after_open,
        {
            "receipt": "receipt",
            END: END,
        },
    )
    builder.add_edge("receipt", END)

    return builder.compile(checkpointer=active_checkpointer)


async def run_open_account_graph(
    graph: Any,
    payload: ServicingPayload,
    meta: dict[str, Any],
) -> ServiceResult:
    """Invoke or resume the compiled Open Account graph keyed by `task_id`."""
    task_id = str(meta.get("task_id") or "task_default")
    thread_id = f"{payload.mode}_{task_id}"
    config: dict[str, Any] = {"configurable": {"thread_id": thread_id}}

    # Check if we are resuming an interrupted/failed execute run on the same task_id
    state_snapshot = await graph.aget_state(config)
    if (
        payload.mode == "execute"
        and state_snapshot is not None
        and getattr(state_snapshot, "next", None)
    ):
        final_state = await graph.ainvoke(None, config)
    else:
        initial_state: OpenAccountState = {
            "mode": payload.mode,
            "values": dict(payload.values),
            "identity_token": meta.get("identity_token"),
            "approval_token": meta.get("approval_token"),
            "request_id": str(meta.get("request_id") or "req_open"),
            "conversation_id": str(meta.get("conversation_id") or "conv_open"),
            "task_id": task_id,
        }
        final_state = await graph.ainvoke(initial_state, config)

    raw_res = final_state.get("service_result")
    if isinstance(raw_res, dict):
        return ServiceResult.model_validate(raw_res)
    return ServiceResult(
        status="refused",
        code="empty_graph_output",
        errors=["Open Account graph finished without producing a ServiceResult"],
    )
