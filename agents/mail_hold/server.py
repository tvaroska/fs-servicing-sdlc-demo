"""A2A server for mail hold agent."""

import logging

from agents.common.a2a_server import (
    build_a2a_agent_card,
    build_a2a_app,
    build_sdk_agent_card,
)
from agents.common.config import get_self_url
from agents.common.logging import setup_logging
from agents.common.metrics import setup_metrics
from agents.common.tracing import setup_tracing

from .agent import execute

setup_logging("mail_hold")
setup_tracing("mail_hold")
setup_metrics("mail_hold")
logger = logging.getLogger(__name__)

AGENT_NAME = "mail_hold"
PORT = 8202

_INPUT_SCHEMA = {
    "type": "object",
    "required": ["customer_id", "start_date", "end_date", "address"],
    "properties": {
        "customer_id": {
            "type": "string",
            "description": "System-provided customer identifier",
            "x-internal": True,
        },
        "start_date": {
            "type": "string",
            "format": "date",
            "description": "First day of hold (YYYY-MM-DD)",
        },
        "end_date": {
            "type": "string",
            "format": "date",
            "description": "Last day of hold (YYYY-MM-DD)",
        },
        "address": {
            "type": "string",
            "description": "Full mailing address to hold mail for",
        },
    },
}

AGENT_CARD = build_a2a_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Places a temporary hold on mail delivery for a customer address",
    display_name="Mail Hold",
    risk_level="low",
    input_schema=_INPUT_SCHEMA,
)

_sdk_card = build_sdk_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Places a temporary hold on mail delivery for a customer address",
    display_name="Mail Hold",
    risk_level="low",
    input_schema=_INPUT_SCHEMA,
)

app = build_a2a_app(
    agent_card=_sdk_card,
    execute_fn=execute,
    agent_name=AGENT_NAME,
    registry_card=AGENT_CARD,
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
