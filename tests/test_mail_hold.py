"""Tests for the mail hold agent and A2A server."""

import pytest

from agents.mail_hold.agent import MAIL_HOLD_GRAPH, execute, validate_mail_hold
from agents.mail_hold.server import AGENT_CARD, app

from .conftest import a2a_request, extract_result, make_a2a_client

# --- Validation / execute tests ---


def test_validate_mail_hold_valid():
    result = validate_mail_hold("2026-04-01", "2026-04-15")
    assert result["valid"] is True
    assert result["start_date"] == "2026-04-01"
    assert result["end_date"] == "2026-04-15"


def test_validate_mail_hold_end_before_start():
    result = validate_mail_hold("2026-04-15", "2026-04-01")
    assert result["valid"] is False
    assert any("after" in e for e in result["errors"])


def test_validate_mail_hold_exceeds_90_days():
    result = validate_mail_hold("2026-01-01", "2026-07-01")
    assert result["valid"] is False
    assert any("90" in e for e in result["errors"])


def test_validate_mail_hold_invalid_date_format():
    result = validate_mail_hold("not-a-date", "2026-04-15")
    assert result["valid"] is False
    assert any("start_date" in e for e in result["errors"])

    result2 = validate_mail_hold("2026-04-01", "bad")
    assert result2["valid"] is False
    assert any("end_date" in e for e in result2["errors"])


def test_execute_success():
    data = {
        "customer_id": "CUST001",
        "start_date": "2026-04-01",
        "end_date": "2026-04-15",
        "address": "123 Main St, Springfield, IL 62701",
    }
    result = execute(data)
    assert result["status"] == "completed"
    assert result["customer_id"] == "CUST001"
    assert result["hold_days"] == 14
    assert result["address"] == "123 Main St, Springfield, IL 62701"


def test_execute_invalid_data():
    data = {
        "customer_id": "CUST001",
        "start_date": "2026-04-15",
        "end_date": "2026-04-01",
        "address": "123 Main St",
    }
    result = execute(data)
    assert result["status"] == "error"
    assert len(result["errors"]) > 0


def test_execute_missing_fields():
    result = execute({"customer_id": "CUST001"})
    assert result["status"] == "error"
    assert any("start_date" in e for e in result["errors"])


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
    assert data["name"] == "mail_hold"
    assert data["supportedInterfaces"][0]["protocolVersion"] == "1.0"


def test_mail_hold_uses_compiled_langgraph():
    assert hasattr(MAIL_HOLD_GRAPH, "invoke")
    assert "validate" in MAIL_HOLD_GRAPH.nodes
    assert "process" in MAIL_HOLD_GRAPH.nodes


async def test_task_send(client):
    payload = {
        "customer_id": "CUST001",
        "start_date": "2026-05-01",
        "end_date": "2026-05-15",
        "address": "789 Pine Rd, Austin, TX 73301",
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    result = extract_result(resp.json())
    assert result["status"] == "completed"
    assert result["hold_days"] == 14


async def test_task_send_invalid(client):
    payload = {
        "customer_id": "CUST001",
        "start_date": "2026-05-15",
        "end_date": "2026-05-01",
        "address": "789 Pine Rd, Austin, TX 73301",
    }
    resp = await client.post("/", json=a2a_request(payload))
    assert resp.status_code == 200
    result = extract_result(resp.json())
    assert result["status"] == "error"


def test_agent_card_has_a2a_fields():
    assert AGENT_CARD["name"] == "mail_hold"
    assert AGENT_CARD["extensions"]["risk_level"] == "low"
    assert "input_schema" in AGENT_CARD["extensions"]
