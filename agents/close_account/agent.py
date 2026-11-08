"""LangGraph execution agent for account closures."""

import uuid
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

from agents.common.config import get_customer_by_id

tracer = trace.get_tracer(__name__)

VALID_REASONS = ("voluntary", "dormant", "fraud")


class CloseAccountState(TypedDict, total=False):
    """State passed through the Close Account LangGraph pipeline."""

    data: dict[str, Any]
    valid: bool
    result: dict[str, Any]


def validate_closure(
    reason: str,
    account_id: str | None = None,
    customer_id: str | None = None,
    transfer_account_id: str | None = None,
) -> dict[str, Any]:
    """Validate account closure reason and account ownership when provided."""
    errors: list[str] = []

    if reason not in VALID_REASONS:
        errors.append(f"reason must be one of: {', '.join(VALID_REASONS)}")

    if customer_id is not None and account_id is not None:
        if not isinstance(account_id, str) or not account_id.strip():
            errors.append("account_id is required")
        else:
            customer = get_customer_by_id(customer_id)
            if customer is None:
                errors.append(f"customer_id '{customer_id}' not found")
            else:
                owned_ids = {acct.account_id for acct in customer.accounts}
                if account_id not in owned_ids:
                    errors.append(
                        f"account_id '{account_id}' does not exist or is not owned by {customer_id}"
                    )
                if transfer_account_id:
                    if transfer_account_id == account_id:
                        errors.append("transfer_account_id must differ from account_id")
                    elif transfer_account_id not in owned_ids:
                        errors.append(
                            f"transfer_account_id '{transfer_account_id}' does not exist "
                            f"or is not owned by {customer_id}"
                        )

    if errors:
        return {"valid": False, "errors": errors}

    return {"valid": True, "reason": reason}


def process_close_account(
    customer_id: str,
    account_id: str,
    reason: str,
    transfer_account_id: str | None = None,
) -> dict[str, Any]:
    """Validate inputs and process a simulated account closure."""
    validation = validate_closure(
        reason,
        account_id=account_id,
        customer_id=customer_id,
        transfer_account_id=transfer_account_id,
    )
    if not validation["valid"]:
        return {"status": "error", "errors": validation["errors"]}

    confirmation_id = uuid.uuid4().hex[:10].upper()

    result: dict[str, Any] = {
        "status": "completed",
        "customer_id": customer_id,
        "account_id": account_id,
        "reason": reason,
        "confirmation_id": confirmation_id,
        "message": (
            f"Account {account_id} closed for customer {customer_id} "
            f"(reason: {reason}). Confirmation: {confirmation_id}."
        ),
    }

    if transfer_account_id:
        result["transfer_account_id"] = transfer_account_id
        result["message"] = (
            f"Account {account_id} closed for customer {customer_id} "
            f"(reason: {reason}). Remaining balance transferred to "
            f"{transfer_account_id}. Confirmation: {confirmation_id}."
        )

    return result


def _validate_node(state: CloseAccountState) -> dict[str, Any]:
    data = state.get("data", {})
    required = ["customer_id", "account_id", "reason"]
    missing = [
        f
        for f in required
        if f not in data or not isinstance(data[f], str) or not data[f].strip()
    ]
    if missing:
        return {
            "valid": False,
            "result": {"status": "error", "errors": [f"{f} is required" for f in missing]},
        }
    validation = validate_closure(
        data["reason"],
        account_id=data["account_id"],
        customer_id=data["customer_id"],
        transfer_account_id=data.get("transfer_account_id"),
    )
    if not validation["valid"]:
        return {
            "valid": False,
            "result": {"status": "error", "errors": validation["errors"]},
        }
    return {"valid": True}


def _process_node(state: CloseAccountState) -> dict[str, Any]:
    data = state["data"]
    return {
        "result": process_close_account(
            customer_id=data["customer_id"],
            account_id=data["account_id"],
            reason=data["reason"],
            transfer_account_id=data.get("transfer_account_id"),
        )
    }


def _route_after_validation(state: CloseAccountState) -> str:
    return "process" if state.get("valid") else END


def _build_graph() -> Any:
    graph = StateGraph(CloseAccountState)
    graph.add_node("validate", _validate_node)
    graph.add_node("process", _process_node)
    graph.add_edge(START, "validate")
    graph.add_conditional_edges("validate", _route_after_validation, ["process", END])
    graph.add_edge("process", END)
    return graph.compile()


CLOSE_ACCOUNT_GRAPH = _build_graph()


def execute(data: dict[str, Any]) -> dict[str, Any]:
    """Execute an account closure request through the compiled LangGraph workflow."""
    with tracer.start_as_current_span("close_account.execute") as span:
        span.set_attribute("app.customer_id", str(data.get("customer_id", "")))
        span.set_attribute("app.workflow_type", "close_account")
        span.set_attribute("app.reason", str(data.get("reason", "")))

        out = CLOSE_ACCOUNT_GRAPH.invoke({"data": data})
        result: dict[str, Any] = out["result"]
        span.set_attribute("app.result_status", result.get("status", "unknown"))
        return result
