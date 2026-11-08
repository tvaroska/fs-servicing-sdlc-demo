"""A2A server for new account agent."""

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

setup_logging("new_account")
setup_tracing("new_account")
setup_metrics("new_account")
logger = logging.getLogger(__name__)

AGENT_NAME = "open_new_account"
PORT = 8203

_INPUT_SCHEMA = {
    "type": "object",
    "required": ["customer_id", "account_type", "initial_deposit"],
    "properties": {
        "customer_id": {
            "type": "string",
            "description": "System-provided customer identifier",
            "x-internal": True,
        },
        "account_type": {
            "type": "string",
            "enum": ["checking", "savings"],
            "description": "Type of account to open",
        },
        "initial_deposit": {
            "type": "number",
            "minimum": 25,
            "description": "Opening deposit amount in dollars",
        },
        "currency": {
            "type": "string",
            "default": "USD",
            "description": "Currency code (defaults to USD)",
        },
    },
}

AGENT_CARD = build_a2a_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Opens a new checking or savings account for an existing customer",
    display_name="Open New Account",
    risk_level="high",
    input_schema=_INPUT_SCHEMA,
)

_sdk_card = build_sdk_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Opens a new checking or savings account for an existing customer",
    display_name="Open New Account",
    risk_level="high",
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
