"""Tests for Pydantic models."""

from decimal import Decimal

import pytest

from agents.common.config import get_customer_by_id, get_customer_by_username, get_customers
from agents.common.models import Account, Customer


def test_customer_from_yaml_dict() -> None:
    """Customer model validates from a YAML-style dict with Decimal money."""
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
            {"account_id": "A1", "type": "checking", "balance": "100.00"}
        ],
    }
    c = Customer(**data)
    assert c.customer_id == "C1"
    assert c.addresses[0].type == "primary"
    assert c.accounts[0].balance == Decimal("100.00")


@pytest.mark.parametrize("bad_balance", ["nan", "inf", "-inf", -10, True])
def test_account_rejects_non_finite_or_negative_balance(bad_balance: object) -> None:
    """Account refuses NaN, Infinity, negative, and boolean balances."""
    with pytest.raises(ValueError):
        Account(account_id="A1", type="checking", balance=bad_balance)  # type: ignore[arg-type]


def test_get_customers_loads_yaml() -> None:
    """get_customers returns validated Customer models from YAML."""
    customers = get_customers()
    assert len(customers) == 3
    assert customers[0].customer_id == "CUST001"
    assert len(customers[0].addresses) == 2
    assert len(customers[0].accounts) == 2


def test_get_customer_by_id() -> None:
    cust = get_customer_by_id("CUST002")
    assert cust is not None
    assert cust.full_name == "Maria Jones"
    assert get_customer_by_id("NONEXISTENT") is None


def test_get_customer_by_username() -> None:
    cust = get_customer_by_username("bwilson")
    assert cust is not None
    assert cust.customer_id == "CUST003"
    assert get_customer_by_username("nobody") is None
