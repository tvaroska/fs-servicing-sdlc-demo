"""A2A v1.0 Starlette server for the Address Change specialist (`:8201`, Pass E1)."""

from __future__ import annotations

import os
from typing import Any

import httpx
from a2a.types import AgentCard, AgentSkill
from google.adk.models.base_llm import BaseLlm
from starlette.applications import Starlette

from bank.common.a2a_server import create_servicing_app
from bank.common.adk import AdkServicingAgentExecutor, LlmClientCloser, PromptInjectionGuardPlugin
from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient, RecordsClient
from bank.common.servicing import SkillExtensionSpec, build_servicing_agent_card
from specialists.address_change.address_check import AddressVerifier
from specialists.address_change.agent import build_address_change_agent

PORT = 8201
AGENT_NAME = "address_change"

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["street"],
    "properties": {
        "street": {
            "type": "string",
            "description": "New street address including street number (e.g. '742 Evergreen Ter')",
        },
        "city": {
            "type": "string",
            "description": "City name (e.g. 'Springfield')",
        },
        "state": {
            "type": "string",
            "description": "Two-letter US state code (e.g. 'IL')",
        },
        "zip_code": {
            "type": "string",
            "description": "5-digit ZIP code (e.g. '62704')",
        },
        "replace_mailing": {
            "type": "boolean",
            "description": "Whether to also replace the customer's separate mailing address",
        },
    },
}


def build_address_change_card(url: str | None = None) -> AgentCard:
    resolved_url: str = url or os.getenv("AGENT_URL") or f"http://localhost:{PORT}"
    return build_servicing_agent_card(
        name=AGENT_NAME,
        description="Validate, standardize, and update a customer's primary and mailing address.",
        url=resolved_url,
        version="2.0.0",
        display_name="Address Change Specialist",
        owner="Springfield Customer Operations",
        risk_tier="low",
        skills=[
            AgentSkill(
                id="address_change",
                name="Address Change",
                description="Standardize and update customer address on file",
                tags=["address", "profile", "servicing"],
            )
        ],
        skill_specs={
            "address_change": SkillExtensionSpec(
                input_schema=INPUT_SCHEMA,
                data_scope=["street", "city", "state", "zip_code", "mailing_address"],
            )
        },
    )


AGENT_CARD: AgentCard = build_address_change_card()


def create_address_change_app(
    *,
    verifier: AddressVerifier | None = None,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    egress_client: EgressClient | httpx.AsyncClient | None = None,
    egress_url: str | None = None,
    llm: BaseLlm | None = None,
    gateway_url: str | None = None,
    gateway_http_client: httpx.AsyncClient | None = None,
    agent_url: str | None = None,
) -> Starlette:
    card = build_address_change_card(agent_url) if agent_url else AGENT_CARD
    core_typed = CoreClient.coerce(core_client, base_url=core_url, caller_agent=AGENT_NAME)
    egress_typed = EgressClient.coerce(egress_client, base_url=egress_url, caller_agent=AGENT_NAME)
    adk_agent = build_address_change_agent(
        verifier=verifier,
        core_client=core_typed,
        core_url=core_url,
        egress_client=egress_typed,
        egress_url=egress_url,
        gateway_url=gateway_url,
        gateway_http_client=gateway_http_client,
        llm=llm,
    )
    executor = AdkServicingAgentExecutor(
        AGENT_NAME,
        adk_node=adk_agent,
        plugins=[PromptInjectionGuardPlugin(agent_name=AGENT_NAME, emit_paused_marker=True)],
        records_url=records_url or os.getenv("FS_RECORDS_URL"),
        records_client=records_client,
    )
    del control_plane_client
    managed: list[Any] = [core_typed, egress_typed]
    if llm is None:
        managed.append(LlmClientCloser(adk_agent.model))
    return create_servicing_app(
        agent_card=card,
        executor=executor,
        clients=managed,
    )


def __getattr__(name: str) -> Any:
    if name == "app":
        return create_address_change_app()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", str(PORT)))
    uvicorn.run(create_address_change_app(), host="0.0.0.0", port=port)
