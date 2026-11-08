"""LangGraph execution agent for temporary mail holds."""

from datetime import date
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

tracer = trace.get_tracer(__name__)

MAX_HOLD_DAYS = 90


class MailHoldState(TypedDict, total=False):
    """State passed through the Mail Hold LangGraph pipeline."""

    data: dict[str, Any]
    valid: bool
    result: dict[str, Any]


def validate_mail_hold(start_date: str, end_date: str) -> dict[str, Any]:
    """Validate mail hold date range (ISO dates, end > start, max 90 days)."""
    errors: list[str] = []

    if not isinstance(start_date, str):
        errors.append("start_date must be a valid ISO date (YYYY-MM-DD)")
        start = None
    else:
        try:
            start = date.fromisoformat(start_date)
        except (ValueError, TypeError):
            errors.append("start_date must be a valid ISO date (YYYY-MM-DD)")
            start = None

    if not isinstance(end_date, str):
        errors.append("end_date must be a valid ISO date (YYYY-MM-DD)")
        end = None
    else:
        try:
            end = date.fromisoformat(end_date)
        except (ValueError, TypeError):
            errors.append("end_date must be a valid ISO date (YYYY-MM-DD)")
            end = None

    if start and end:
        if end <= start:
            errors.append("end_date must be after start_date")
        elif (end - start).days > MAX_HOLD_DAYS:
            errors.append(f"Mail hold cannot exceed {MAX_HOLD_DAYS} days")

    if errors:
        return {"valid": False, "errors": errors}

    return {"valid": True, "start_date": str(start), "end_date": str(end)}


def process_mail_hold(
    customer_id: str, start_date: str, end_date: str, address: str
) -> dict[str, Any]:
    """Validate dates and apply a simulated mail hold."""
    if not isinstance(address, str) or not address.strip():
        return {"status": "error", "errors": ["address is required"]}

    validation = validate_mail_hold(start_date, end_date)
    if not validation["valid"]:
        return {"status": "error", "errors": validation["errors"]}

    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    hold_days = (end - start).days

    return {
        "status": "completed",
        "customer_id": customer_id,
        "start_date": start_date,
        "end_date": end_date,
        "address": address,
        "hold_days": hold_days,
        "message": (
            f"Mail hold set for customer {customer_id} "
            f"from {start_date} to {end_date} ({hold_days} days) "
            f"at {address}."
        ),
    }


def _validate_node(state: MailHoldState) -> dict[str, Any]:
    data = state.get("data", {})
    required = ["customer_id", "start_date", "end_date", "address"]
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
    validation = validate_mail_hold(data["start_date"], data["end_date"])
    if not validation["valid"]:
        return {
            "valid": False,
            "result": {"status": "error", "errors": validation["errors"]},
        }
    return {"valid": True}


def _process_node(state: MailHoldState) -> dict[str, Any]:
    data = state["data"]
    return {
        "result": process_mail_hold(
            customer_id=data["customer_id"],
            start_date=data["start_date"],
            end_date=data["end_date"],
            address=data["address"],
        )
    }


def _route_after_validation(state: MailHoldState) -> str:
    return "process" if state.get("valid") else END


def _build_graph() -> Any:
    graph = StateGraph(MailHoldState)
    graph.add_node("validate", _validate_node)
    graph.add_node("process", _process_node)
    graph.add_edge(START, "validate")
    graph.add_conditional_edges("validate", _route_after_validation, ["process", END])
    graph.add_edge("process", END)
    return graph.compile()


MAIL_HOLD_GRAPH = _build_graph()


def execute(data: dict[str, Any]) -> dict[str, Any]:
    """Execute a mail hold request through the compiled LangGraph workflow."""
    with tracer.start_as_current_span("mail_hold.execute") as span:
        span.set_attribute("app.customer_id", str(data.get("customer_id", "")))
        span.set_attribute("app.workflow_type", "mail_hold")

        out = MAIL_HOLD_GRAPH.invoke({"data": data})
        result: dict[str, Any] = out["result"]
        span.set_attribute("app.result_status", result.get("status", "unknown"))
        if "hold_days" in result:
            span.set_attribute("app.hold_days", result["hold_days"])
        return result
