"""A2A-compliant AgentCard and heartbeat models for the agent registry."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class AgentStatus(StrEnum):
    available = "available"
    unavailable = "unavailable"


class RegisterRequest(BaseModel):
    name: str
    url: str
    version: str
    description: str
    capabilities: dict[str, Any] = Field(default_factory=dict)
    defaultInputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    defaultOutputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    skills: list[dict[str, Any]] = Field(default_factory=list)
    extensions: dict[str, Any] = Field(default_factory=dict)


class AgentCard(BaseModel):
    name: str
    url: str
    version: str
    description: str
    capabilities: dict[str, Any] = Field(default_factory=dict)
    defaultInputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    defaultOutputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    skills: list[dict[str, Any]] = Field(default_factory=list)
    extensions: dict[str, Any] = Field(default_factory=dict)
    status: AgentStatus = AgentStatus.available
    last_heartbeat: datetime = Field(default_factory=lambda: datetime.now(UTC))
