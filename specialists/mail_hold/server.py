"""A2A v1.0 Starlette server for the Mail Hold specialist (`:8202`, Pass E1)."""

from __future__ import annotations

import os
from typing import Any

import httpx
from a2a.types import AgentCard, AgentSkill
from starlette.applications import Starlette

from bank.common.a2a_server import ServicingAgentExecutor, create_servicing_app
from bank.common.clients import CoreClient, RecordsClient
from bank.common.servicing import (
    ServiceResult,
    ServicingPayload,
    SkillExtensionSpec,
    build_servicing_agent_card,
)
from specialists.mail_hold.service import handle_mail_hold

PORT = 8202
AGENT_NAME = "mail_hold"

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["start_date", "end_date"],
    "properties": {
        "start_date": {
            "type": "string",
            "description": "Start date of the mail hold in YYYY-MM-DD format",
        },
        "end_date": {
            "type": "string",
            "description": (
                "End date of the mail hold in YYYY-MM-DD format (1 to 90 days after start_date)"
            ),
        },
    },
}


def build_mail_hold_card(url: str | None = None) -> AgentCard:
    resolved_url: str = url or os.getenv("AGENT_URL") or f"http://localhost:{PORT}"
    return build_servicing_agent_card(
        name=AGENT_NAME,
        description="Place a temporary mail hold on a customer's physical mail for 1 to 90 days.",
        url=resolved_url,
        version="2.0.0",
        display_name="Mail Hold Specialist",
        owner="Springfield Operations",
        risk_tier="low",
        skills=[
            AgentSkill(
                id="mail_hold",
                name="Mail Hold",
                description="Place a temporary mail hold for 1 to 90 days",
                tags=["mail", "hold", "servicing"],
            )
        ],
        skill_specs={
            "mail_hold": SkillExtensionSpec(
                input_schema=INPUT_SCHEMA,
                data_scope=["start_date", "end_date"],
            )
        },
    )


AGENT_CARD: AgentCard = build_mail_hold_card()


def create_mail_hold_app(
    *,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
    agent_url: str | None = None,
) -> Starlette:
    card = build_mail_hold_card(agent_url) if agent_url else AGENT_CARD
    core_typed = CoreClient.coerce(core_client, base_url=core_url, caller_agent=AGENT_NAME)

    async def _bound_handler(payload: ServicingPayload, meta: dict[str, Any]) -> ServiceResult:
        return await handle_mail_hold(
            payload,
            meta,
            core_client=core_typed,
        )

    executor = ServicingAgentExecutor(
        AGENT_NAME,
        handler=_bound_handler,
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
        return create_mail_hold_app()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", str(PORT)))
    uvicorn.run(create_mail_hold_app(), host="0.0.0.0", port=port)
