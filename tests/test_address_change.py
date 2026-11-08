"""Tests for the address change agent and A2A server."""

import pytest

from agents.address_change.agent import execute, validate_address
from agents.address_change.server import AGENT_CARD, app

from .conftest import a2a_request, extract_result, make_a2a_client

# --- Tool / execute tests ---


def test_validate_address_valid():
    result = validate_address("123 Main St", "Springfield", "IL", "62701")
    assert result["valid"] is True
    assert result["address"]["street"] == "123 Main St"
    assert result["address"]["zip_code"] == "62701"


def test_validate_address_invalid_zip():
    result = validate_address("123 Main St", "Springfield", "IL", "1234")
    assert result["valid"] is False
    assert any("zip_code" in e for e in result["errors"])


def test_validate_address_alpha_zip():
    result = validate_address("123 Main St", "Springfield", "IL", "abcde")
    assert result["valid"] is False
    assert any("zip_code" in e for e in result["errors"])


def test_validate_address_missing_fields():
    result = validate_address("", "", "", "")
    assert result["valid"] is False
    assert len(result["errors"]) == 4


def test_execute_success():
    data = {
        "customer_id": "CUST001",
        "street": "456 Oak Ave",
        "city": "Denver",
        "state": "CO",
        "zip_code": "80202",
        "effective_date": "2026-04-01",
    }
    result = execute(data)
    assert result["status"] == "completed"
    assert result["customer_id"] == "CUST001"
    assert result["updated_address"]["city"] == "Denver"
    assert result["effective_date"] == "2026-04-01"


def test_execute_invalid_data():
    data = {
        "customer_id": "CUST001",
        "street": "456 Oak Ave",
        "city": "Denver",
        "state": "CO",
        "zip_code": "bad",
        "effective_date": "2026-04-01",
    }
    result = execute(data)
    assert result["status"] == "error"
    assert len(result["errors"]) > 0


def test_execute_missing_fields():
    result = execute({"customer_id": "CUST001"})
    assert result["status"] == "error"
    assert any("street" in e for e in result["errors"])


# --- Server endpoint tests ---


@pytest.fixture
def client():
    return make_a2a_client(app)


async def test_health(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_agent_card_endpoint(client):
    resp = await client.get("/.well-known/agent-card.json")
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "address_change"
    assert data["supportedInterfaces"][0]["protocolVersion"] == "1.0"

    legacy = await client.get("/.well-known/agent.json")
    assert legacy.status_code == 200
    assert legacy.json()["name"] == "address_change"


async def test_task_send(client):
    payload = {
        "customer_id": "CUST001",
        "street": "789 Pine Rd",
        "city": "Austin",
        "state": "TX",
        "zip_code": "73301",
        "effective_date": "2026-05-01",
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    body = resp.json()
    assert body["jsonrpc"] == "2.0"
    result = extract_result(body)
    assert result["status"] == "completed"
    assert result["updated_address"]["city"] == "Austin"


async def test_task_send_invalid(client):
    payload = {
        "customer_id": "CUST001",
        "street": "789 Pine Rd",
        "city": "Austin",
        "state": "TX",
        "zip_code": "bad",
        "effective_date": "2026-05-01",
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    result = extract_result(resp.json())
    assert result["status"] == "error"


def test_agent_card_has_a2a_fields():
    assert AGENT_CARD["name"] == "address_change"
    assert AGENT_CARD["extensions"]["risk_level"] == "low"
    assert "input_schema" in AGENT_CARD["extensions"]
    assert "url" in AGENT_CARD
