"""Google ADK execution agent for address changes."""

import asyncio
import re
import time

from google.adk import Agent
from opentelemetry import trace

from agents.common.config import GEMINI_MODEL

from .enrichment import enrich_address

tracer = trace.get_tracer(__name__)


def validate_address(street: str, city: str, state: str, zip_code: str) -> dict:
    """Validate address fields for format correctness."""
    errors = []
    if not street or not street.strip():
        errors.append("street is required")
    if not city or not city.strip():
        errors.append("city is required")
    if not state or not state.strip():
        errors.append("state is required")
    if not zip_code or not re.match(r"^\d{5}$", zip_code.strip()):
        errors.append("zip_code must be exactly 5 digits")

    if errors:
        return {"valid": False, "errors": errors}

    return {
        "valid": True,
        "address": {
            "street": street.strip(),
            "city": city.strip(),
            "state": state.strip(),
            "zip_code": zip_code.strip(),
        },
    }


def process_address_change(
    customer_id: str,
    street: str,
    city: str,
    state: str,
    zip_code: str,
    effective_date: str,
) -> dict:
    """Validate an address change request and return a confirmation payload."""
    validation = validate_address(street, city, state, zip_code)
    if not validation["valid"]:
        return {"status": "error", "errors": validation["errors"]}

    time.sleep(0.05)

    return {
        "status": "completed",
        "customer_id": customer_id,
        "updated_address": validation["address"],
        "effective_date": effective_date,
        "message": f"Address updated for customer {customer_id}, effective {effective_date}.",
    }


def _is_incomplete(data: dict) -> bool:
    """Return True if address fields resolvable via USPS are missing."""
    for field in ("city", "state", "zip_code"):
        if not data.get(field, "").strip():
            return True
    return False


def execute(data: dict) -> dict:
    """Two-phase execution entry point for A2A task handling.

    - Phase 1: Incomplete address triggers USPS enrichment -> needs_confirmation.
    - Phase 2: confirmed=True skips enrichment and processes directly.
    """
    with tracer.start_as_current_span("address_change.execute") as span:
        span.set_attribute("app.customer_id", data.get("customer_id", ""))
        span.set_attribute("app.workflow_type", "address_change")

        required = ["customer_id", "street", "effective_date"]
        missing = [f for f in required if f not in data or not data[f]]
        if missing:
            span.set_attribute("app.result_status", "error")
            return {"status": "error", "errors": [f"{f} is required" for f in missing]}

        if data.get("confirmed"):
            span.add_event("confirmed_submission")
            result = process_address_change(
                customer_id=data["customer_id"],
                street=data["street"],
                city=data.get("city", ""),
                state=data.get("state", ""),
                zip_code=data.get("zip_code", ""),
                effective_date=data["effective_date"],
            )
            span.set_attribute("app.result_status", result.get("status", "unknown"))
            return result

        if _is_incomplete(data):
            span.add_event("enrichment_triggered")
            enrichment = asyncio.run(
                enrich_address(
                    street=data.get("street", ""),
                    city=data.get("city", ""),
                    state=data.get("state", ""),
                    zip_code=data.get("zip_code", ""),
                )
            )

            if enrichment["enriched"]:
                span.set_attribute("app.result_status", "needs_confirmation")
                span.set_attribute("app.enrichment_confidence", enrichment["confidence"])
                return {
                    "status": "needs_confirmation",
                    "original": {
                        k: data.get(k, "")
                        for k in ("street", "city", "state", "zip_code")
                    },
                    "suggested": enrichment["suggested"],
                    "changes": enrichment["changes"],
                    "confidence": enrichment["confidence"],
                    "message": "We resolved your address via USPS. Please confirm.",
                }

            if not enrichment["enriched"] and enrichment.get("reason"):
                span.set_attribute("app.result_status", "error")
                return {
                    "status": "error",
                    "message": enrichment["reason"],
                }

        result = process_address_change(
            customer_id=data["customer_id"],
            street=data["street"],
            city=data.get("city", ""),
            state=data.get("state", ""),
            zip_code=data.get("zip_code", ""),
            effective_date=data["effective_date"],
        )
        span.set_attribute("app.result_status", result.get("status", "unknown"))
        return result


agent = Agent(
    name="address_change",
    description="Updates a customer's mailing or primary address on file",
    model=GEMINI_MODEL,
    instruction=(
        "You process address change requests for banking customers. "
        "When given an address change request, use the process_address_change tool "
        "to validate and apply the change. Ask for any missing information before proceeding."
    ),
    tools=[process_address_change],
)
