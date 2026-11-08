"""Tests for the new account agent and A2A server."""

import pytest

from agents.new_account.agent import NEW_ACCOUNT_GRAPH, execute, validate_account
from agents.new_account.server import AGENT_CARD, app

from .conftest import a2a_request, extract_result, make_a2a_client

# --- Validation / execute tests ---


def test_validate_account_valid_checking():
    result = validate_account("checking", 100)
    assert result["valid"] is True
    assert result["account_type"] == "checking"
    assert result["initial_deposit"] == 100


def test_validate_account_valid_savings():
    result = validate_account("savings", 25)
    assert result["valid"] is True
    assert result["account_type"] == "savings"


def test_validate_account_invalid_type():
    result = validate_account("money_market", 100)
    assert result["valid"] is False
    assert any("account_type" in e for e in result["errors"])


def test_validate_account_deposit_below_minimum():
    result = validate_account("checking", 10)
    assert result["valid"] is False
    assert any("25" in e for e in result["errors"])


def test_validate_account_deposit_not_a_number():
    result = validate_account("checking", "abc")
    assert result["valid"] is False
    assert any("number" in e for e in result["errors"])


def test_execute_success():
    data = {
        "customer_id": "CUST001",
        "account_type": "savings",
        "initial_deposit": 500,
    }
    result = execute(data)
    assert result["status"] == "completed"
    assert result["customer_id"] == "CUST001"
    assert result["account_type"] == "savings"
    assert result["initial_deposit"] == 500
    assert result["currency"] == "USD"
    assert len(result["account_number"]) == 10


def test_execute_with_currency():
    data = {
        "customer_id": "CUST001",
        "account_type": "checking",
        "initial_deposit": 100,
        "currency": "EUR",
    }
    result = execute(data)
    assert result["status"] == "completed"
    assert result["currency"] == "EUR"


def test_execute_invalid_data():
    data = {
        "customer_id": "CUST001",
        "account_type": "invalid",
        "initial_deposit": 100,
    }
    result = execute(data)
    assert result["status"] == "error"
    assert len(result["errors"]) > 0


def test_execute_missing_fields():
    result = execute({"customer_id": "CUST001"})
    assert result["status"] == "error"
    assert any("account_type" in e for e in result["errors"])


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
    assert data["name"] == "open_new_account"
    assert data["supportedInterfaces"][0]["protocolVersion"] == "1.0"


def test_new_account_uses_compiled_langgraph():
    assert hasattr(NEW_ACCOUNT_GRAPH, "invoke")
    assert "validate" in NEW_ACCOUNT_GRAPH.nodes
    assert "process" in NEW_ACCOUNT_GRAPH.nodes


async def test_task_send(client):
    payload = {
        "customer_id": "CUST001",
        "account_type": "checking",
        "initial_deposit": 250,
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    result = extract_result(resp.json())
    assert result["status"] == "completed"
    assert result["account_type"] == "checking"
    assert result["initial_deposit"] == 250
    assert len(result["account_number"]) == 10


async def test_task_send_invalid(client):
    payload = {
        "customer_id": "CUST001",
        "account_type": "checking",
        "initial_deposit": 5,
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    result = extract_result(resp.json())
    assert result["status"] == "error"


def test_agent_card_has_a2a_fields():
    assert AGENT_CARD["name"] == "open_new_account"
    assert AGENT_CARD["extensions"]["risk_level"] == "high"
    assert "input_schema" in AGENT_CARD["extensions"]
