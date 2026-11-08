"""Pydantic models for Customer, Account, and Address."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, field_validator


class Address(BaseModel):
    """Customer postal address."""

    street: str
    city: str
    state: str
    zip: str
    type: Literal["primary", "mailing"]


class Account(BaseModel):
    """Customer bank account with Decimal monetary balance."""

    account_id: str
    type: Literal["checking", "savings"]
    balance: Decimal

    @field_validator("balance", mode="before")
    @classmethod
    def _validate_balance(cls, value: Decimal | int | float | str) -> Decimal:
        if isinstance(value, bool):
            msg = "balance must not be a boolean"
            raise ValueError(msg)
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        if not dec.is_finite():
            msg = "balance must be finite"
            raise ValueError(msg)
        if dec < Decimal("0.00"):
            msg = "balance must not be negative"
            raise ValueError(msg)
        return dec.quantize(Decimal("0.01"))


class Customer(BaseModel):
    """Customer profile loaded from configuration."""

    customer_id: str
    username: str
    password: str
    full_name: str
    email: str
    phone: str
    addresses: list[Address]
    accounts: list[Account]
