"""Agent discovery via the Agent Registry."""

import asyncio
import logging
from typing import Any

import httpx

from agents.common.config import REGISTRY_URL

logger = logging.getLogger(__name__)

REFRESH_INTERVAL = 30


class AgentDiscovery:
    """Queries the Agent Registry and maintains an in-memory map of available agents."""

    def __init__(self, registry_url: str = REGISTRY_URL) -> None:
        self._registry_url = registry_url
        self._agents: dict[str, dict[str, Any]] = {}

    @property
    def agents(self) -> dict[str, dict[str, Any]]:
        """Map of agent name -> agent card dict."""
        return dict(self._agents)

    def get_agent(self, name: str) -> dict[str, Any] | None:
        return self._agents.get(name)

    async def refresh(self, client: httpx.AsyncClient) -> None:
        """Fetch available agents from the registry and update the local map."""
        try:
            resp = await client.get(
                f"{self._registry_url}/agents", params={"status": "available"}
            )
            resp.raise_for_status()
            agents_list = resp.json()
            self._agents = {a["name"]: a for a in agents_list}
            logger.info(
                "Discovered %d agent(s): %s",
                len(self._agents),
                list(self._agents.keys()),
            )
        except httpx.HTTPError as e:
            logger.warning("Failed to refresh agents from registry: %s", e)

    async def refresh_loop(self, client: httpx.AsyncClient) -> None:
        """Periodically refresh agent list from registry."""
        while True:
            await self.refresh(client)
            await asyncio.sleep(REFRESH_INTERVAL)
