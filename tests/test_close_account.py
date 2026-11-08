"""Tests for the close account agent and A2A server."""

import pytest

from agents.close_account.agent import CLOSE_ACCOUNT_GRAPH, execute, validate_closure
from agents.close_account.server import AGENT_CARD, app

from .conftest import a2a_request, extract_result, make_a2a_client

# --- Validation / execute tests ---


def test_validate_closure_valid_voluntary():
    result = validate_closure("voluntary")
    assert result["valid"] is True
    assert result["reason"] == "voluntary"


def test_validate_closure_valid_dormant():
    result = validate_closure("dormant")
    assert result["valid"] is True


def test_validate_closure_valid_fraud():
    result = validate_closure("fraud")
    assert result["valid"] is True


def test_validate_closure_invalid_reason():
    result = validate_closure("bankruptcy")
    assert result["valid"] is False
    assert any("reason" in e for e in result["errors"])


def test_execute_success():
    data = {
        "customer_id": "CUST001",
        "account_id": "ACC-1001",
        "reason": "voluntary",
    }
    result = execute(data)
    assert result["status"] == "completed"
    assert result["customer_id"] == "CUST001"
    assert result["account_id"] == "ACC-1001"
    assert result["reason"] == "voluntary"
    assert len(result["confirmation_id"]) == 10


def test_execute_with_transfer():
    data = {
        "customer_id": "CUST001",
        "account_id": "ACC-1001",
        "reason": "voluntary",
        "transfer_account_id": "ACC-1002",
    }
    result = execute(data)
    assert result["status"] == "completed"
    assert result["transfer_account_id"] == "ACC-1002"
    assert "ACC-1002" in result["message"]


def test_execute_invalid_reason():
    data = {
        "customer_id": "CUST001",
        "account_id": "ACC-1001",
        "reason": "invalid",
    }
    result = execute(data)
    assert result["status"] == "error"
    assert len(result["errors"]) > 0


def test_execute_missing_fields():
    result = execute({"customer_id": "CUST001"})
    assert result["status"] == "error"
    assert any("account_id" in e for e in result["errors"])
    assert any("reason" in e for e in result["errors"])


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
    assert data["name"] == "close_account"
    assert data["supportedInterfaces"][0]["protocolVersion"] == "1.0"


def test_close_account_uses_compiled_langgraph():
    assert hasattr(CLOSE_ACCOUNT_GRAPH, "invoke")
    assert "validate" in CLOSE_ACCOUNT_GRAPH.nodes
    assert "process" in CLOSE_ACCOUNT_GRAPH.nodes


async def test_task_send(client):
    payload = {
        "customer_id": "CUST001",
        "account_id": "ACC-1001",
        "reason": "voluntary",
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    result = extract_result(resp.json())
    assert result["status"] == "completed"
    assert result["account_id"] == "ACC-1001"
    assert len(result["confirmation_id"]) == 10


async def test_task_send_invalid(client):
    payload = {
        "customer_id": "CUST001",
        "account_id": "ACC-1001",
        "reason": "invalid_reason",
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    result = extract_result(resp.json())
    assert result["status"] == "error"


def test_agent_card_has_a2a_fields():
    assert AGENT_CARD["name"] == "close_account"
    assert AGENT_CARD["extensions"]["risk_level"] == "high"
    assert "input_schema" in AGENT_CARD["extensions"]
