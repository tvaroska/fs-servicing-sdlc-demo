"""Tests for Pydantic models."""

from datetime import UTC, datetime

from agents.common.config import get_customer_by_id, get_customer_by_username, get_customers
from agents.common.models import (
    ConversationMessage,
    Customer,
    RequestStatus,
    ServiceRequest,
)


def test_customer_from_yaml_dict():
    """Customer model validates from a YAML-style dict."""
    data = {
        "customer_id": "C1",
        "username": "user1",
        "password": "pw",
        "full_name": "User One",
        "email": "u@example.com",
        "phone": "555-0000",
        "addresses": [
            {"street": "1 Main", "city": "Town", "state": "CA", "zip": "90000", "type": "primary"}
        ],
        "accounts": [
            {"account_id": "A1", "type": "checking", "balance": 100.0}
        ],
    }
    c = Customer(**data)
    assert c.customer_id == "C1"
    assert c.addresses[0].type == "primary"
    assert c.accounts[0].balance == 100.0


def test_service_request_defaults():
    """ServiceRequest gets uuid, status=submitted, and timestamps by default."""
    req = ServiceRequest(customer_id="C1", original_text="help")
    assert req.request_id  # non-empty uuid
    assert req.status == RequestStatus.submitted
    assert isinstance(req.created_at, datetime)
    assert isinstance(req.updated_at, datetime)
    assert req.workflow_type is None
    assert req.extracted_data == {}
    assert req.result is None
    assert req.conversation == []


def test_conversation_message_timestamp_default():
    """ConversationMessage gets a UTC timestamp by default."""
    before = datetime.now(UTC)
    msg = ConversationMessage(role="customer", message="hello")
    after = datetime.now(UTC)
    assert before <= msg.timestamp <= after


def test_get_customers_loads_yaml():
    """get_customers returns validated Customer models from YAML."""
    customers = get_customers()
    assert len(customers) == 3
    assert customers[0].customer_id == "CUST001"
    assert len(customers[0].addresses) == 2
    assert len(customers[0].accounts) == 2


def test_get_customer_by_id():
    assert get_customer_by_id("CUST002").full_name == "Maria Jones"
    assert get_customer_by_id("NONEXISTENT") is None


def test_get_customer_by_username():
    assert get_customer_by_username("bwilson").customer_id == "CUST003"
    assert get_customer_by_username("nobody") is None
