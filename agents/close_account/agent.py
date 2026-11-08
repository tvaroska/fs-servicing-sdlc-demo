"""LangGraph execution agent for account closures."""

import time
import uuid
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

tracer = trace.get_tracer(__name__)

VALID_REASONS = ("voluntary", "dormant", "fraud")


class CloseAccountState(TypedDict, total=False):
    """State passed through the Close Account LangGraph pipeline."""

    data: dict[str, Any]
    valid: bool
    result: dict[str, Any]


def validate_closure(reason: str) -> dict:
    """Validate account closure reason."""
    errors = []

    if reason not in VALID_REASONS:
        errors.append(f"reason must be one of: {', '.join(VALID_REASONS)}")

    if errors:
        return {"valid": False, "errors": errors}

    return {"valid": True, "reason": reason}


def process_close_account(
    customer_id: str,
    account_id: str,
    reason: str,
    transfer_account_id: str | None = None,
) -> dict:
    """Validate inputs and process a simulated account closure."""
    validation = validate_closure(reason)
    if not validation["valid"]:
        return {"status": "error", "errors": validation["errors"]}

    time.sleep(0.05)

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
    missing = [f for f in required if f not in data or not data[f]]
    if missing:
        return {
            "valid": False,
            "result": {"status": "error", "errors": [f"{f} is required" for f in missing]},
        }
    validation = validate_closure(data["reason"])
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


def execute(data: dict) -> dict:
    """Execute an account closure request through the compiled LangGraph workflow."""
    with tracer.start_as_current_span("close_account.execute") as span:
        span.set_attribute("app.customer_id", data.get("customer_id", ""))
        span.set_attribute("app.workflow_type", "close_account")
        span.set_attribute("app.reason", data.get("reason", ""))

        out = CLOSE_ACCOUNT_GRAPH.invoke({"data": data})
        result = out["result"]
        span.set_attribute("app.result_status", result.get("status", "unknown"))
        return result
