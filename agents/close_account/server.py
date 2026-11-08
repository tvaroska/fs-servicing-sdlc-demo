"""A2A server for close account agent."""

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

setup_logging("close_account")
setup_tracing("close_account")
setup_metrics("close_account")
logger = logging.getLogger(__name__)

AGENT_NAME = "close_account"
PORT = 8204

_INPUT_SCHEMA = {
    "type": "object",
    "required": ["customer_id", "account_id", "reason"],
    "properties": {
        "customer_id": {
            "type": "string",
            "description": "System-provided customer identifier",
            "x-internal": True,
        },
        "account_id": {"type": "string", "description": "ID of the account to close"},
        "reason": {
            "type": "string",
            "enum": ["voluntary", "dormant", "fraud"],
            "description": "Reason for closing the account",
        },
        "transfer_account_id": {
            "type": "string",
            "description": "Account to transfer remaining balance to (optional)",
        },
    },
}

AGENT_CARD = build_a2a_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Closes an existing checking or savings account for a customer",
    display_name="Close Account",
    risk_level="high",
    input_schema=_INPUT_SCHEMA,
)

_sdk_card = build_sdk_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Closes an existing checking or savings account for a customer",
    display_name="Close Account",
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
