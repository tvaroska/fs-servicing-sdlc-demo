"""A2A-compliant AgentCard and heartbeat models for the agent registry."""

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class AgentStatus(StrEnum):
    available = "available"
    unavailable = "unavailable"


class RegisterRequest(BaseModel):
    name: str
    url: str
    version: str
    description: str
    capabilities: dict = Field(default_factory=dict)
    defaultInputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    defaultOutputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    skills: list[dict] = Field(default_factory=list)
    extensions: dict = Field(default_factory=dict)


class AgentCard(BaseModel):
    name: str
    url: str
    version: str
    description: str
    capabilities: dict = Field(default_factory=dict)
    defaultInputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    defaultOutputModes: list[str] = Field(default_factory=lambda: ["text/plain"])
    skills: list[dict] = Field(default_factory=list)
    extensions: dict = Field(default_factory=dict)
    status: AgentStatus = AgentStatus.available
    last_heartbeat: datetime = None

    def model_post_init(self, __context):
        if self.last_heartbeat is None:
            self.last_heartbeat = datetime.now(UTC)
