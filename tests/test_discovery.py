"""Tests for command agent discovery module."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from agents.command.discovery import AgentDiscovery

SAMPLE_AGENTS = [
    {
        "name": "address_change",
        "url": "http://localhost:8201",
        "version": "1.0.0",
        "description": "Updates a customer's mailing or primary address on file",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "address_change",
                "name": "Address Change",
                "description": "Updates a customer's mailing or primary address on file",
            }
        ],
        "extensions": {
            "display_name": "Address Change",
            "risk_level": "low",
            "input_schema": {
                "type": "object",
                "required": [
                    "customer_id",
                    "street",
                    "city",
                    "state",
                    "zip_code",
                    "effective_date",
                ],
                "properties": {
                    "customer_id": {"type": "string"},
                    "street": {"type": "string"},
                    "city": {"type": "string"},
                    "state": {"type": "string"},
                    "zip_code": {"type": "string", "pattern": "^\\d{5}$"},
                    "effective_date": {"type": "string", "format": "date"},
                },
            },
        },
        "status": "available",
    },
    {
        "name": "open_new_account",
        "url": "http://localhost:8203",
        "version": "1.0.0",
        "description": "Opens a new checking or savings account for an existing customer",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "open_new_account",
                "name": "Open New Account",
                "description": "Opens a new checking or savings account for an existing customer",
            }
        ],
        "extensions": {
            "display_name": "Open New Account",
            "risk_level": "high",
            "input_schema": {
                "type": "object",
                "required": ["customer_id", "account_type", "initial_deposit"],
                "properties": {
                    "customer_id": {"type": "string"},
                    "account_type": {"type": "string", "enum": ["checking", "savings"]},
                    "initial_deposit": {"type": "number", "minimum": 25},
                    "currency": {"type": "string", "default": "USD"},
                },
            },
        },
        "status": "available",
    },
]


def _mock_client(agents_list):
    """Create a mock httpx client that returns the given agents list."""
    client = AsyncMock(spec=httpx.AsyncClient)
    mock_resp = AsyncMock()
    mock_resp.json = lambda: agents_list
    mock_resp.raise_for_status = lambda: None
    client.get.return_value = mock_resp
    return client


async def test_refresh_populates_agents():
    discovery = AgentDiscovery()
    client = _mock_client(SAMPLE_AGENTS)

    await discovery.refresh(client)

    assert len(discovery.agents) == 2
    assert "address_change" in discovery.agents
    assert "open_new_account" in discovery.agents


async def test_refresh_filters_available_only():
    """Verify that refresh requests only available agents from the registry."""
    discovery = AgentDiscovery(registry_url="http://test-registry:8000")
    client = _mock_client([])

    await discovery.refresh(client)

    client.get.assert_called_once()
    call_args = client.get.call_args
    assert "http://test-registry:8000/agents" in call_args[0][0]
    assert call_args[1]["params"] == {"status": "available"}


async def test_refresh_handles_error():
    """Verify refresh doesn't crash on HTTP errors."""
    discovery = AgentDiscovery()
    client = AsyncMock(spec=httpx.AsyncClient)
    client.get.side_effect = httpx.ConnectError("connection refused")

    await discovery.refresh(client)

    assert len(discovery.agents) == 0


async def test_refresh_replaces_stale_agents():
    """When an agent disappears from the registry, it's removed from the map."""
    discovery = AgentDiscovery()
    client_full = _mock_client(SAMPLE_AGENTS)
    await discovery.refresh(client_full)
    assert len(discovery.agents) == 2

    client_partial = _mock_client([SAMPLE_AGENTS[0]])
    await discovery.refresh(client_partial)
    assert len(discovery.agents) == 1
    assert "address_change" in discovery.agents
    assert "open_new_account" not in discovery.agents


async def test_get_agent():
    discovery = AgentDiscovery()
    client = _mock_client(SAMPLE_AGENTS)
    await discovery.refresh(client)

    card = discovery.get_agent("address_change")
    assert card is not None
    assert card["url"] == "http://localhost:8201"

    assert discovery.get_agent("nonexistent") is None


async def test_agents_property_returns_copy():
    """Ensure the agents property returns a copy, not the internal dict."""
    discovery = AgentDiscovery()
    client = _mock_client(SAMPLE_AGENTS)
    await discovery.refresh(client)

    agents_copy = discovery.agents
    agents_copy["fake"] = {}
    assert "fake" not in discovery.agents


async def test_refresh_loop_calls_refresh(monkeypatch):
    """Verify refresh_loop calls refresh periodically."""
    discovery = AgentDiscovery()
    call_count = 0

    async def mock_refresh(client):
        del client
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(discovery, "refresh", mock_refresh)
    monkeypatch.setattr("agents.command.discovery.REFRESH_INTERVAL", 0)

    client = AsyncMock(spec=httpx.AsyncClient)
    with pytest.raises(asyncio.CancelledError):
        await discovery.refresh_loop(client)

    assert call_count >= 2
