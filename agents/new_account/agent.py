"""LangGraph execution agent for new account opening."""

import time
import uuid
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

tracer = trace.get_tracer(__name__)

VALID_ACCOUNT_TYPES = ("checking", "savings")
MIN_DEPOSIT = 25


class NewAccountState(TypedDict, total=False):
    """State passed through the Open New Account LangGraph pipeline."""

    data: dict[str, Any]
    valid: bool
    result: dict[str, Any]


def validate_account(account_type: str, initial_deposit: float) -> dict:
    """Validate account type and minimum opening deposit."""
    errors = []

    if account_type not in VALID_ACCOUNT_TYPES:
        errors.append(
            f"account_type must be one of: {', '.join(VALID_ACCOUNT_TYPES)}"
        )

    try:
        deposit = float(initial_deposit)
        if deposit < MIN_DEPOSIT:
            errors.append(f"initial_deposit must be at least ${MIN_DEPOSIT}")
    except (ValueError, TypeError):
        errors.append("initial_deposit must be a number")
        deposit = None

    if errors:
        return {"valid": False, "errors": errors}

    return {"valid": True, "account_type": account_type, "initial_deposit": deposit}


def process_new_account(
    customer_id: str,
    account_type: str,
    initial_deposit: float,
    currency: str = "USD",
) -> dict:
    """Validate inputs and open a simulated checking or savings account."""
    validation = validate_account(account_type, initial_deposit)
    if not validation["valid"]:
        return {"status": "error", "errors": validation["errors"]}

    time.sleep(0.05)

    account_number = uuid.uuid4().hex[:10].upper()

    return {
        "status": "completed",
        "customer_id": customer_id,
        "account_number": account_number,
        "account_type": account_type,
        "initial_deposit": validation["initial_deposit"],
        "currency": currency,
        "message": (
            f"New {account_type} account {account_number} opened for customer "
            f"{customer_id} with initial deposit of {currency} "
            f"{validation['initial_deposit']:.2f}."
        ),
    }


def _validate_node(state: NewAccountState) -> dict[str, Any]:
    data = state.get("data", {})
    required = ["customer_id", "account_type", "initial_deposit"]
    missing = [f for f in required if f not in data or data[f] in (None, "")]
    if missing:
        return {
            "valid": False,
            "result": {"status": "error", "errors": [f"{f} is required" for f in missing]},
        }
    validation = validate_account(data["account_type"], data["initial_deposit"])
    if not validation["valid"]:
        return {
            "valid": False,
            "result": {"status": "error", "errors": validation["errors"]},
        }
    return {"valid": True}


def _process_node(state: NewAccountState) -> dict[str, Any]:
    data = state["data"]
    return {
        "result": process_new_account(
            customer_id=data["customer_id"],
            account_type=data["account_type"],
            initial_deposit=data["initial_deposit"],
            currency=data.get("currency") or "USD",
        )
    }


def _route_after_validation(state: NewAccountState) -> str:
    return "process" if state.get("valid") else END


def _build_graph() -> Any:
    graph = StateGraph(NewAccountState)
    graph.add_node("validate", _validate_node)
    graph.add_node("process", _process_node)
    graph.add_edge(START, "validate")
    graph.add_conditional_edges("validate", _route_after_validation, ["process", END])
    graph.add_edge("process", END)
    return graph.compile()


NEW_ACCOUNT_GRAPH = _build_graph()


def execute(data: dict) -> dict:
    """Execute a new account request through the compiled LangGraph workflow."""
    with tracer.start_as_current_span("new_account.execute") as span:
        span.set_attribute("app.customer_id", data.get("customer_id", ""))
        span.set_attribute("app.workflow_type", "new_account")
        span.set_attribute("app.account_type", data.get("account_type", ""))

        out = NEW_ACCOUNT_GRAPH.invoke({"data": data})
        result = out["result"]
        span.set_attribute("app.result_status", result.get("status", "unknown"))
        return result
