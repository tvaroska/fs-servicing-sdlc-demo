"""Command agent A2A v1.0 server."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from starlette.applications import Starlette

from agents.common.a2a_server import build_a2a_app_custom, build_sdk_agent_card
from agents.common.config import get_self_url
from agents.common.logging import setup_logging
from agents.common.metrics import setup_metrics
from agents.common.tracing import setup_tracing_adk

from .a2a_executor import CommandAgentExecutor
from .agent import root_agent, start_discovery, stop_discovery

setup_logging("command_agent")
setup_tracing_adk("command_agent")
setup_metrics("command_agent")
logger = logging.getLogger(__name__)

AGENT_NAME = "command_agent"
PORT = 8100

session_service = InMemorySessionService()
runner = Runner(
    agent=root_agent,
    app_name=AGENT_NAME,
    session_service=session_service,
)

executor = CommandAgentExecutor(runner=runner, session_service=session_service)

_sdk_card = build_sdk_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description=(
        "Banking service orchestrator that classifies requests and routes to execution agents"
    ),
    display_name="Command Agent",
    risk_level="orchestrator",
)


@asynccontextmanager
async def _discovery_lifespan(_app: Starlette) -> AsyncIterator[None]:
    await start_discovery()
    try:
        yield
    finally:
        await stop_discovery()


app = build_a2a_app_custom(
    agent_card=_sdk_card,
    executor=executor,
    agent_name=AGENT_NAME,
    register_with_registry=False,
    extra_lifespan=_discovery_lifespan,
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
