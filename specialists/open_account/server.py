"""A2A v1.0 Starlette server for the LangGraph Open Account specialist (`:8203`, Pass E1)."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from a2a.types import AgentCard, AgentSkill
from langgraph.checkpoint.memory import InMemorySaver
from starlette.applications import Starlette

from bank.common.a2a_server import ServicingAgentExecutor, create_servicing_app
from bank.common.clients import CoreClient, RecordsClient
from bank.common.servicing import (
    ServiceResult,
    ServicingPayload,
    SkillExtensionSpec,
    build_servicing_agent_card,
)
from specialists.open_account.graph import build_open_account_graph, run_open_account_graph

PORT = 8203
AGENT_NAME = "open_account"

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["account_type", "initial_deposit"],
    "properties": {
        "account_type": {
            "type": "string",
            "enum": ["checking", "savings"],
            "description": "Type of bank account to open ('checking' or 'savings')",
        },
        "initial_deposit": {
            "type": "number",
            "minimum": 25,
            "description": "Initial opening deposit in USD (minimum $25.00)",
        },
        "funding_account": {
            "type": "string",
            "x-customer-handle": "account",
            "description": (
                "On-file source account handle for the opening deposit "
                "(e.g. 'checking ending 2001')"
            ),
        },
    },
}


def build_open_account_card(url: str | None = None) -> AgentCard:
    resolved_url: str = url or os.getenv("AGENT_URL") or f"http://localhost:{PORT}"
    return build_servicing_agent_card(
        name=AGENT_NAME,
        description=(
            "Open a new checking or savings account with eligibility, sanctions screening, "
            "regulatory disclosure, and idempotent funding from an on-file account."
        ),
        url=resolved_url,
        version="2.0.0",
        display_name="Open Account Specialist",
        owner="Springfield Core Account Operations",
        risk_tier="high",
        skills=[
            AgentSkill(
                id="open_account",
                name="Open Account",
                description="Open a new checking or savings account funded from an on-file account",
                tags=["account", "open", "savings", "checking", "servicing"],
            )
        ],
        skill_specs={
            "open_account": SkillExtensionSpec(
                input_schema=INPUT_SCHEMA,
                data_scope=["account_id", "balance", "full_name"],
            )
        },
    )


AGENT_CARD: AgentCard = build_open_account_card()


def create_open_account_app(
    *,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
    agent_url: str | None = None,
    sanctions_path: Path | None = None,
    disclosure_path: Path | None = None,
    checkpointer: InMemorySaver | None = None,
    fail_in_open_hook: Callable[[], None] | None = None,
) -> Starlette:
    card = build_open_account_card(agent_url) if agent_url else AGENT_CARD
    core_typed = CoreClient.coerce(core_client, base_url=core_url, caller_agent=AGENT_NAME)
    graph = build_open_account_graph(
        core_client=core_typed,
        core_url=core_url,
        sanctions_path=sanctions_path,
        disclosure_path=disclosure_path,
        checkpointer=checkpointer,
        fail_in_open_hook=fail_in_open_hook,
    )

    async def _handler(payload: ServicingPayload, meta: dict[str, Any]) -> ServiceResult:
        return await run_open_account_graph(graph, payload, meta)

    executor = ServicingAgentExecutor(
        AGENT_NAME,
        handler=_handler,
        records_url=records_url or os.getenv("FS_RECORDS_URL"),
        records_client=records_client,
    )
    app = create_servicing_app(
        agent_card=card,
        executor=executor,
        clients=[core_typed],
    )
    app.state.graph = graph
    return app


def __getattr__(name: str) -> Any:
    if name == "app":
        return create_open_account_app()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", str(PORT)))
    uvicorn.run(create_open_account_app(), host="0.0.0.0", port=port)
