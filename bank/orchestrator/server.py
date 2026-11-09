"""A2A v1.0 Starlette server for the Orchestrator (`:8100`, Build Plan §4)."""

from __future__ import annotations

import os
from collections.abc import Mapping

import httpx
from a2a.types import AgentCard, AgentSkill
from google.adk.models.base_llm import BaseLlm
from starlette.applications import Starlette

from bank.common.a2a_server import create_servicing_app
from bank.common.servicing import SkillExtensionSpec, build_servicing_agent_card
from bank.control_plane.store import ControlPlaneStore
from bank.core.store import CoreStore
from bank.orchestrator.agent import build_orchestrator_agent
from bank.orchestrator.dispatch import SpecialistDispatcher
from bank.orchestrator.executor import OrchestratorExecutor
from bank.orchestrator.toolset import ServicingToolset
from bank.records.store import RecordsStore

PORT = 8100
AGENT_NAME = "orchestrator"


def build_orchestrator_card(url: str | None = None) -> AgentCard:
    resolved_url: str = url or os.getenv("ORCHESTRATOR_URL") or f"http://localhost:{PORT}"
    return build_servicing_agent_card(
        name=AGENT_NAME,
        description="Springfield Savings customer servicing orchestrator.",
        url=resolved_url,
        version="2.0.0",
        display_name="Servicing Orchestrator",
        owner="Springfield Digital Banking",
        risk_tier="low",
        skills=[
            AgentSkill(
                id="servicing_orchestrator",
                name="Servicing Orchestrator",
                description="Plan and coordinate customer servicing requests across specialists",
                tags=["orchestrator", "servicing"],
            )
        ],
        skill_specs={
            "servicing_orchestrator": SkillExtensionSpec(
                input_schema={"type": "object", "properties": {}},
                data_scope=[],
            )
        },
    )


AGENT_CARD: AgentCard = build_orchestrator_card()


def create_orchestrator_app(
    *,
    control_plane_store: ControlPlaneStore | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
    core_store: CoreStore | None = None,
    core_client: httpx.AsyncClient | None = None,
    core_url: str | None = None,
    records_store: RecordsStore | None = None,
    records_client: httpx.AsyncClient | None = None,
    records_url: str | None = None,
    egress_client: httpx.AsyncClient | None = None,
    egress_url: str | None = None,
    specialist_clients: Mapping[str, httpx.AsyncClient] | None = None,
    llm: BaseLlm | None = None,
    agent_url: str | None = None,
) -> Starlette:
    card = build_orchestrator_card(agent_url) if agent_url else AGENT_CARD
    toolset = ServicingToolset(
        control_plane_store=control_plane_store,
        control_plane_client=control_plane_client,
        control_plane_url=control_plane_url,
        core_store=core_store,
        core_client=core_client,
        core_url=core_url,
        records_store=records_store,
    )
    dispatcher = SpecialistDispatcher(
        control_plane_store=control_plane_store,
        control_plane_client=control_plane_client,
        control_plane_url=control_plane_url,
        core_store=core_store,
        core_client=core_client,
        core_url=core_url,
        records_store=records_store,
        records_client=records_client,
        records_url=records_url,
        egress_client=egress_client,
        egress_url=egress_url,
        specialist_clients=specialist_clients,
    )
    adk_agent = build_orchestrator_agent(toolset=toolset, llm=llm)
    executor = OrchestratorExecutor(
        agent=adk_agent,
        toolset=toolset,
        dispatcher=dispatcher,
    )
    app = create_servicing_app(
        agent_card=card,
        executor=executor,  # type: ignore[arg-type]
    )
    app.state.executor = executor
    app.state.toolset = toolset
    app.state.dispatcher = dispatcher
    return app


def __getattr__(name: str) -> Starlette:
    if name == "app":
        return create_orchestrator_app()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", str(PORT)))
    uvicorn.run(create_orchestrator_app(), host="0.0.0.0", port=port)

