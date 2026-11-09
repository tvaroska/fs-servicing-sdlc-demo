"""A2A v1.0 Starlette server for the Close Account specialist (`:8204`, Pass E1)."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import httpx
from a2a.types import AgentCard, AgentSkill
from starlette.applications import Starlette

from bank.common.a2a_server import ServicingAgentExecutor, create_servicing_app
from bank.common.clients import CoreClient, RecordsClient
from bank.common.servicing import SkillExtensionSpec, build_servicing_agent_card
from specialists.close_account.workflow import build_close_account_workflow

PORT = 8204
AGENT_NAME = "close_account"

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["account", "reason"],
    "properties": {
        "account": {
            "type": "string",
            "x-customer-handle": "account",
            "description": "Customer account handle to close (e.g. 'checking ending 1001')",
        },
        "payout_account": {
            "type": "string",
            "x-customer-handle": "account",
            "description": (
                "On-file destination account handle for remaining balance "
                "(e.g. 'savings ending 1002')"
            ),
        },
        "reason": {
            "type": "string",
            "enum": ["voluntary", "dormant", "fraud"],
            "description": "Reason for closing the account",
        },
    },
}


def build_close_account_card(url: str | None = None) -> AgentCard:
    resolved_url: str = url or os.getenv("AGENT_URL") or f"http://localhost:{PORT}"
    return build_servicing_agent_card(
        name=AGENT_NAME,
        description=(
            "Close an open customer bank account, transfer remaining funds to an on-file "
            "payout account, and cancel any linked debit card."
        ),
        url=resolved_url,
        version="2.0.0",
        display_name="Close Account Specialist",
        owner="Springfield Core Account Operations",
        risk_tier="high",
        skills=[
            AgentSkill(
                id="close_account",
                name="Close Account",
                description="Close a customer account with balance payout and card cancellation",
                tags=["account", "close", "high-risk", "servicing"],
            )
        ],
        skill_specs={
            "close_account": SkillExtensionSpec(
                input_schema=INPUT_SCHEMA,
                data_scope=["account_id", "balance", "address_changed_days", "debit_card_token"],
            )
        },
    )


AGENT_CARD: AgentCard = build_close_account_card()


def create_close_account_app(
    *,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
    agent_url: str | None = None,
    fail_in_close_hook: Callable[[], None] | None = None,
) -> Starlette:
    card = build_close_account_card(agent_url) if agent_url else AGENT_CARD
    core_typed = CoreClient.coerce(core_client, base_url=core_url, caller_agent=AGENT_NAME)
    workflow = build_close_account_workflow(
        core_client=core_typed,
        core_url=core_url,
        fail_in_close_hook=fail_in_close_hook,
    )
    executor = ServicingAgentExecutor(
        AGENT_NAME,
        adk_node=workflow,
        records_url=records_url or os.getenv("FS_RECORDS_URL"),
        records_client=records_client,
    )
    return create_servicing_app(
        agent_card=card,
        executor=executor,
        clients=[core_typed],
    )


def __getattr__(name: str) -> Any:
    if name == "app":
        return create_close_account_app()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", str(PORT)))
    uvicorn.run(create_close_account_app(), host="0.0.0.0", port=port)
