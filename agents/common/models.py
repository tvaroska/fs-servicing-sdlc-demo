"""Pydantic models for Customer, ServiceRequest, and related types."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class RequestStatus(StrEnum):
    submitted = "submitted"
    in_progress = "in_progress"
    awaiting_info = "awaiting_info"
    awaiting_approval = "awaiting_approval"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class Address(BaseModel):
    street: str
    city: str
    state: str
    zip: str
    type: Literal["primary", "mailing"]


class Account(BaseModel):
    account_id: str
    type: Literal["checking", "savings"]
    balance: float


class Customer(BaseModel):
    customer_id: str
    username: str
    password: str
    full_name: str
    email: str
    phone: str
    addresses: list[Address]
    accounts: list[Account]


class ConversationMessage(BaseModel):
    role: Literal["customer", "agent"]
    message: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ServiceRequest(BaseModel):
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    trace_id: str | None = None
    customer_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: RequestStatus = RequestStatus.submitted
    original_text: str
    workflow_type: str | None = None
    extracted_data: dict = Field(default_factory=dict)
    result: dict | None = None
    conversation: list[ConversationMessage] = Field(default_factory=list)
