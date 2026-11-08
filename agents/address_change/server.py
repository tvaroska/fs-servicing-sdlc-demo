"""A2A v1.0 server for the Google ADK address change agent."""

import logging

from agents.common.a2a_server import (
    build_a2a_agent_card,
    build_a2a_app,
    build_sdk_agent_card,
)
from agents.common.config import get_self_url
from agents.common.logging import setup_logging
from agents.common.metrics import setup_metrics
from agents.common.tracing import setup_tracing_adk

from .agent import execute

setup_logging("address_change")
setup_tracing_adk("address_change")
setup_metrics("address_change")
logger = logging.getLogger(__name__)

AGENT_NAME = "address_change"
PORT = 8201

_INPUT_SCHEMA = {
    "type": "object",
    "required": ["customer_id", "street", "effective_date"],
    "properties": {
        "customer_id": {
            "type": "string",
            "description": "System-provided customer identifier",
            "x-internal": True,
        },
        "street": {
            "type": "string",
            "description": "Street address including number (e.g. '742 Evergreen Ter')",
        },
        "city": {
            "type": "string",
            "description": "City name (optional — resolved via USPS if missing)",
        },
        "state": {
            "type": "string",
            "description": "Two-letter US state code (optional — resolved via USPS if missing)",
        },
        "zip_code": {
            "type": "string",
            "description": "5-digit ZIP code (optional — resolved via USPS if missing)",
        },
        "effective_date": {
            "type": "string",
            "format": "date",
            "description": "Date the change takes effect (YYYY-MM-DD)",
        },
        "confirmed": {
            "type": "boolean",
            "description": "Set to true when customer has confirmed enriched address data",
            "x-internal": True,
        },
    },
}

AGENT_CARD = build_a2a_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Updates a customer's mailing or primary address on file",
    display_name="Address Change",
    risk_level="low",
    input_schema=_INPUT_SCHEMA,
)

_sdk_card = build_sdk_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Updates a customer's mailing or primary address on file",
    display_name="Address Change",
    risk_level="low",
    input_schema=_INPUT_SCHEMA,
)

app = build_a2a_app(
    agent_card=_sdk_card,
    execute_fn=execute,
    agent_name=AGENT_NAME,
    port=PORT,
    registry_card=AGENT_CARD,
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
