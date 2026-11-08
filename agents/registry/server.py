"""FastAPI agent registry service."""

import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from agents.common.logging import setup_logging
from agents.common.metrics import setup_metrics
from agents.common.tracing import setup_tracing

from .models import AgentCard, AgentStatus, RegisterRequest

setup_logging("registry")
setup_tracing("agent_registry")
setup_metrics("agent_registry")
logger = logging.getLogger(__name__)

HEARTBEAT_TIMEOUT_SECONDS = 60

app = FastAPI(title="Agent Registry")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_agents: dict[str, AgentCard] = {}
_known_cards: dict[str, AgentCard] = {}


def _check_heartbeats() -> None:
    """Mark agents with stale heartbeats as unavailable."""
    now = datetime.now(UTC)
    for card in _agents.values():
        elapsed = (now - card.last_heartbeat).total_seconds()
        if elapsed > HEARTBEAT_TIMEOUT_SECONDS:
            card.status = AgentStatus.unavailable


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/agents/register")
async def register_agent(req: RegisterRequest) -> AgentCard:
    card = AgentCard(**req.model_dump())
    _agents[card.name] = card
    _known_cards[card.name] = card
    logger.info(
        "Agent registered: %s at %s",
        card.name,
        card.url,
        extra={"agent_name": card.name},
    )
    return card


@app.post("/agents/{name}/heartbeat")
async def heartbeat(name: str) -> dict[str, str]:
    if name not in _agents:
        if name in _known_cards:
            _agents[name] = _known_cards[name].model_copy(deep=True)
        else:
            raise HTTPException(status_code=404, detail="Agent not found")
    _agents[name].last_heartbeat = datetime.now(UTC)
    _agents[name].status = AgentStatus.available
    return {"status": "ok"}


@app.get("/agents")
async def list_agents(
    status: Annotated[AgentStatus | None, Query()] = None,
) -> list[AgentCard]:
    _check_heartbeats()
    agents = list(_agents.values())
    if status is not None:
        agents = [a for a in agents if a.status == status]
    return agents


@app.get("/agents/{name}")
async def get_agent(name: str) -> AgentCard:
    if name not in _agents:
        raise HTTPException(status_code=404, detail="Agent not found")
    _check_heartbeats()
    return _agents[name]


@app.delete("/agents/{name}")
async def delete_agent(name: str) -> dict[str, str]:
    if name not in _agents:
        raise HTTPException(status_code=404, detail="Agent not found")
    del _agents[name]
    _known_cards.pop(name, None)
    return {"status": "deleted"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
