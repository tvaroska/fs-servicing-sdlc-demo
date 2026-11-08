"""Tests for the agent registry service."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from agents.registry.server import _agents, app


@pytest.fixture(autouse=True)
def clear_agents():
    _agents.clear()
    yield
    _agents.clear()


@pytest.fixture
def client():
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


SAMPLE_AGENT = {
    "name": "address_change",
    "url": "http://localhost:8201",
    "version": "1.0.0",
    "description": "Handles address change requests",
    "capabilities": {"streaming": False, "pushNotifications": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "address_change",
            "name": "Address Change",
            "description": "Handles address change requests",
        }
    ],
    "extensions": {
        "display_name": "Address Change",
        "risk_level": "low",
        "input_schema": {"type": "object", "properties": {"address": {"type": "string"}}},
    },
}


async def test_health(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_register_agent(client):
    resp = await client.post("/agents/register", json=SAMPLE_AGENT)
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "address_change"
    assert data["status"] == "available"

    resp = await client.get("/agents")
    assert len(resp.json()) == 1


async def test_register_upsert(client):
    await client.post("/agents/register", json=SAMPLE_AGENT)
    updated = {**SAMPLE_AGENT, "version": "2.0.0"}
    resp = await client.post("/agents/register", json=updated)
    assert resp.status_code == 200
    assert resp.json()["version"] == "2.0.0"

    resp = await client.get("/agents")
    assert len(resp.json()) == 1


async def test_get_agent(client):
    await client.post("/agents/register", json=SAMPLE_AGENT)
    resp = await client.get("/agents/address_change")
    assert resp.status_code == 200
    assert resp.json()["name"] == "address_change"


async def test_get_agent_not_found(client):
    resp = await client.get("/agents/nonexistent")
    assert resp.status_code == 404


async def test_heartbeat(client):
    await client.post("/agents/register", json=SAMPLE_AGENT)
    resp = await client.post("/agents/address_change/heartbeat")
    assert resp.status_code == 200


async def test_heartbeat_not_found(client):
    resp = await client.post("/agents/nonexistent/heartbeat")
    assert resp.status_code == 404


async def test_heartbeat_expiry(client):
    await client.post("/agents/register", json=SAMPLE_AGENT)

    # Move heartbeat into the past
    past = datetime.now(UTC) - timedelta(seconds=120)
    _agents["address_change"].last_heartbeat = past

    resp = await client.get("/agents")
    agents = resp.json()
    assert len(agents) == 1
    assert agents[0]["status"] == "unavailable"


async def test_heartbeat_restores_availability(client):
    await client.post("/agents/register", json=SAMPLE_AGENT)

    # Expire the agent
    past = datetime.now(UTC) - timedelta(seconds=120)
    _agents["address_change"].last_heartbeat = past

    # Heartbeat should restore
    await client.post("/agents/address_change/heartbeat")
    resp = await client.get("/agents/address_change")
    assert resp.json()["status"] == "available"


async def test_delete_agent(client):
    await client.post("/agents/register", json=SAMPLE_AGENT)
    resp = await client.delete("/agents/address_change")
    assert resp.status_code == 200

    resp = await client.get("/agents")
    assert len(resp.json()) == 0


async def test_delete_not_found(client):
    resp = await client.delete("/agents/nonexistent")
    assert resp.status_code == 404


async def test_filter_by_status(client):
    await client.post("/agents/register", json=SAMPLE_AGENT)
    other = {
        **SAMPLE_AGENT,
        "name": "mail_hold",
        "extensions": {**SAMPLE_AGENT["extensions"], "display_name": "Mail Hold"},
    }
    await client.post("/agents/register", json=other)

    # Expire one agent
    past = datetime.now(UTC) - timedelta(seconds=120)
    _agents["mail_hold"].last_heartbeat = past

    resp = await client.get("/agents", params={"status": "available"})
    agents = resp.json()
    assert len(agents) == 1
    assert agents[0]["name"] == "address_change"

    resp = await client.get("/agents", params={"status": "unavailable"})
    assert len(resp.json()) == 1
    assert resp.json()[0]["name"] == "mail_hold"
