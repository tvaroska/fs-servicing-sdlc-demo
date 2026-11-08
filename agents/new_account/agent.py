"""LangGraph execution agent for new account opening."""

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

tracer = trace.get_tracer(__name__)

VALID_ACCOUNT_TYPES = ("checking", "savings")
MIN_DEPOSIT = Decimal("25.00")


class NewAccountState(TypedDict, total=False):
    """State passed through the Open New Account LangGraph pipeline."""

    data: dict[str, Any]
    valid: bool
    result: dict[str, Any]


def _parse_deposit(value: Decimal | float | int | str | None) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec.quantize(Decimal("0.01"))


def validate_account(
    account_type: str, initial_deposit: Decimal | float | int | str
) -> dict[str, Any]:
    """Validate account type and minimum opening deposit."""
    errors: list[str] = []

    if account_type not in VALID_ACCOUNT_TYPES:
        errors.append(
            f"account_type must be one of: {', '.join(VALID_ACCOUNT_TYPES)}"
        )

    dec = _parse_deposit(initial_deposit)
    if dec is None:
        errors.append("initial_deposit must be a number")
        deposit: float | None = None
    elif dec < MIN_DEPOSIT:
        errors.append(f"initial_deposit must be at least ${int(MIN_DEPOSIT)}")
        deposit = None
    else:
        deposit = float(dec)

    if errors:
        return {"valid": False, "errors": errors}

    return {"valid": True, "account_type": account_type, "initial_deposit": deposit}


def process_new_account(
    customer_id: str,
    account_type: str,
    initial_deposit: Decimal | float | int | str,
    currency: str = "USD",
) -> dict[str, Any]:
    """Validate inputs and open a simulated checking or savings account."""
    validation = validate_account(account_type, initial_deposit)
    if not validation["valid"]:
        return {"status": "error", "errors": validation["errors"]}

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


def execute(data: dict[str, Any]) -> dict[str, Any]:
    """Execute a new account request through the compiled LangGraph workflow."""
    with tracer.start_as_current_span("new_account.execute") as span:
        span.set_attribute("app.customer_id", str(data.get("customer_id", "")))
        span.set_attribute("app.workflow_type", "new_account")
        span.set_attribute("app.account_type", str(data.get("account_type", "")))

        out = NEW_ACCOUNT_GRAPH.invoke({"data": data})
        result: dict[str, Any] = out["result"]
        span.set_attribute("app.result_status", result.get("status", "unknown"))
        return result
