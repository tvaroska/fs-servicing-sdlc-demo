"""LangGraph `StateGraph` for Open Account (`:8203`, Build Plan §3.8, Pass E1)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, TypedDict

import httpx
import yaml
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.clients import CoreClient, ServiceClientError
from bank.common.identity import (
    AGENT_OR_BANK_AUDIENCES,
    IdentityTokenError,
    verify_identity_token,
)
from bank.common.money import MoneyError, format_money, parse_money
from bank.common.servicing import ServiceResult, ServicingPayload

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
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
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    sanctions_path: Path | None = None,
    disclosure_path: Path | None = None,
    checkpointer: InMemorySaver | None = None,
) -> Any:
    """Build and compile the Open Account `StateGraph` with an `InMemorySaver` checkpointer."""
    core_typed = CoreClient.coerce(core_client, base_url=core_url, caller_agent="open_account")
    resolved_sanctions = sanctions_path or DEFAULT_SANCTIONS_PATH
    resolved_disclosure = disclosure_path or DEFAULT_DISCLOSURE_PATH
    active_checkpointer = checkpointer if checkpointer is not None else InMemorySaver()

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
            claims = verify_identity_token(
                identity_token,
                expected_role="customer",
                expected_audience=AGENT_OR_BANK_AUDIENCES,
            )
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

        try:
            facts_data = await core_typed.get_customer_facts(
                claims.sub,
                identity_token=identity_token,
                request_id=request_id,
                agent_name="open_account",
            )
        except ServiceClientError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code=exc.code or "core_facts_failed",
                    errors=[exc.message],
                ).model_dump(mode="json")
            }

        accounts = list(facts_data.accounts)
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

        # Screen strictly the full_name on file in Core (never caller applicant_name) so a
        # hostile caller cannot evade sanctions checks by submitting a forged name.
        customer_name = str(facts_data.full_name).strip()
        if not customer_name:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="missing_customer_name",
                    errors=["Customer full name on file in Core is missing"],
                ).model_dump(mode="json")
            }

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
        if not resolved_sanctions.is_file():
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="missing_sanctions_list",
                    errors=["Sanctions screening list file is missing"],
                ).model_dump(mode="json")
            }
        raw = yaml.safe_load(resolved_sanctions.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("sanctioned_names"), list):
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="invalid_sanctions_list",
                    errors=["Sanctions screening list file is malformed"],
                ).model_dump(mode="json")
            }
        sanctioned = {str(n).strip().lower() for n in raw["sanctioned_names"] if str(n).strip()}
        candidate = str(state.get("customer_name") or "").strip().lower()
        hit = bool(candidate and candidate in sanctioned)
        return {"sanctions_hit": hit}

    def _after_sanctions(state: OpenAccountState) -> str:
        if state.get("service_result"):
            return END
        return "disclosure"

    async def disclosure_node(state: OpenAccountState) -> dict[str, Any]:
        del state
        if not resolved_disclosure.is_file():
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="missing_disclosure_file",
                    errors=["Required savings disclosure file is missing"],
                ).model_dump(mode="json")
            }
        text = resolved_disclosure.read_text(encoding="utf-8").strip()
        if not text:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="empty_disclosure_file",
                    errors=["Required savings disclosure file is empty"],
                ).model_dump(mode="json")
            }
        return {
            "disclosure_id": DISCLOSURE_ID,
            "disclosure_text": text,
        }

    def _after_disclosure(state: OpenAccountState) -> str:
        if state.get("service_result"):
            return END
        return "ready"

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
            id_claims = verify_identity_token(
                identity_token,
                expected_role="customer",
                expected_audience=AGENT_OR_BANK_AUDIENCES,
            )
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
        if not funding_id:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="funding_account_required",
                    errors=["Opening an account requires an owned funding account"],
                ).model_dump(mode="json")
            }
        approved_values: dict[str, Any] = {
            "account_type": account_type,
            "initial_deposit": str(deposit),
            "funding_account_id": funding_id,
        }

        try:
            verify_approval_token(
                approval_token,
                expected_aud="open_account",
                expected_sub=id_claims.sub,
                expected_act="open_account",
                expected_values=approved_values,
                expected_step="open",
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
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code="funding_account_required",
                    errors=["Opening an account requires an owned funding account"],
                ).model_dump(mode="json")
            }

        account_type = str(state["account_type"])
        deposit_str = str(state["deposit_str"])
        identity_token = str(state["identity_token"])
        approval_token = str(state["approval_token"])
        request_id = str(state.get("request_id") or "req_open_exec")

        try:
            rcpt_model = await core_typed.fund_account_open(
                account_type=account_type,
                initial_deposit=deposit_str,
                funding_account_id=funding_id,
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step="fund",
                request_id=request_id,
                agent_name="open_account",
            )
        except ServiceClientError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code=exc.code or "fund_failed",
                    errors=[exc.message],
                ).model_dump(mode="json")
            }

        return {
            "funded": True,
            "transfer_receipt": rcpt_model.model_dump(mode="json"),
        }

    def _after_fund(state: OpenAccountState) -> str:
        if state.get("service_result"):
            return END
        return "open"

    async def open_node(state: OpenAccountState) -> dict[str, Any]:
        if state.get("opened") and state.get("open_receipt"):
            return {}

        account_type = str(state["account_type"])
        deposit_str = str(state["deposit_str"])
        funding_id = str(state.get("funding_account_id") or "")
        identity_token = str(state["identity_token"])
        approval_token = str(state["approval_token"])
        request_id = str(state.get("request_id") or "req_open_exec")

        try:
            rcpt_model = await core_typed.open_account(
                account_type=account_type,
                initial_deposit=deposit_str,
                funding_account_id=funding_id or None,
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step="open",
                request_id=request_id,
                agent_name="open_account",
            )
        except ServiceClientError as exc:
            return {
                "service_result": ServiceResult(
                    status="refused",
                    code=exc.code or "open_failed",
                    errors=[exc.message],
                ).model_dump(mode="json")
            }

        return {
            "opened": True,
            "open_receipt": rcpt_model.model_dump(mode="json"),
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
    builder.add_node("eligibility", eligibility_node)
    builder.add_node("sanctions", sanctions_node)
    builder.add_node("disclosure", disclosure_node)
    builder.add_node("ready", ready_node)

    builder.add_node("verify_token", verify_token_node)
    builder.add_node("fund", fund_node)
    builder.add_node("open", open_node)
    builder.add_node("receipt", receipt_node)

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
    builder.add_conditional_edges(
        "sanctions",
        _after_sanctions,
        {
            "disclosure": "disclosure",
            END: END,
        },
    )
    builder.add_conditional_edges(
        "disclosure",
        _after_disclosure,
        {
            "ready": "ready",
            END: END,
        },
    )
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
