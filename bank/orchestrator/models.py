"""Typed Pydantic models and tool return schemas for the Servicing Orchestrator."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field

from bank.common.clients.control_plane import (
    ApprovalRecordModel,
    HandoffRecordModel,
    PolicyDecisionModel,
)
from bank.common.servicing import ServiceResult

StepPhase = Literal["completed", "input_required", "awaiting_approval", "stopped", "refused"]
TurnStatus = Literal["completed", "input_required", "stopped", "failed"]


class QueuedSkillResponse(TypedDict):
    status: Literal["queued"]
    skill: str
    agent: str
    values: dict[str, Any]


class AccountHandleEntry(TypedDict, total=False):
    account_id: str
    handle: str
    type: str
    last4: str
    status: str


class AccountLookupResponse(TypedDict, total=False):
    found: bool
    handle: str
    type: str
    error: str


class HandoffToolResponse(TypedDict):
    status: Literal["handoff_requested"]
    reason: str


class A2aRpcMessage(TypedDict):
    messageId: str
    role: str
    contextId: str
    parts: list[dict[str, Any]]


class A2aRpcParams(TypedDict):
    message: A2aRpcMessage
    metadata: dict[str, str]


class A2aRpcEnvelope(TypedDict):
    jsonrpc: Literal["2.0"]
    id: str
    method: Literal["SendMessage"]
    params: A2aRpcParams


class CustomerHandlesBundle(BaseModel):
    account_handles: list[str] = Field(default_factory=list)
    card_handles: list[str] = Field(default_factory=list)
    account_entries: list[AccountHandleEntry] = Field(default_factory=list)


class CatalogVersionStamps(BaseModel):
    agent_cards: dict[str, str] = Field(default_factory=dict)
    image_digests: dict[str, str] = Field(default_factory=dict)


class VendorResolution(BaseModel):
    values: dict[str, Any] | None = None
    error: ServiceResult | None = None


class ApprovalCardView(BaseModel):
    approval_id: str
    request_id: str
    specialist: str
    action: str
    values: dict[str, Any] = Field(default_factory=dict)
    values_hash: str
    required_steps: list[str] = Field(default_factory=list)
    completed_steps: list[dict[str, Any]] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    disclosure: str | None = None
    callback_required: bool = False
    display: dict[str, Any] = Field(default_factory=dict)
    facts: dict[str, Any] = Field(default_factory=dict)


class StepOutcome(BaseModel):
    phase: StepPhase
    skill: str
    agent_name: str
    agent_url: str = ""
    specialist_task_id: str | None = None
    code: str | None = None
    message: str = ""
    question: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)
    prepared_values: dict[str, Any] = Field(default_factory=dict)
    approval: ApprovalRecordModel | None = None
    approval_card: ApprovalCardView | None = None
    receipt: dict[str, Any] | None = None
    handoff: HandoffRecordModel | None = None
    decision: PolicyDecisionModel | None = None
    result: ServiceResult | None = None


class PlannedCall(BaseModel):
    skill: str
    agent_name: str
    agent_url: str
    values: dict[str, Any] = Field(default_factory=dict)
    specialist_task_id: str | None = None
    user_text: str | None = None


class ActiveStep(BaseModel):
    skill: str
    agent_name: str
    agent_url: str
    values: dict[str, Any] = Field(default_factory=dict)
    phase: Literal["input_required", "awaiting_approval"]
    specialist_task_id: str | None = None
    prepared_values: dict[str, Any] = Field(default_factory=dict)
    approval_id: str | None = None
    approval_card: ApprovalCardView | None = None


class ExecutionPlan(BaseModel):
    active_step: ActiveStep | None = None
    pending_steps: list[PlannedCall] = Field(default_factory=list)
    planned_actions: list[str] = Field(default_factory=list)
    completed_messages: list[str] = Field(default_factory=list)
    receipts: list[dict[str, Any]] = Field(default_factory=list)


class OrchestratorTurnResult(BaseModel):
    status: TurnStatus
    code: str | None = None
    response: str
    question: str | None = None
    approval_card: ApprovalCardView | None = None
    approval_form: ApprovalCardView | None = None
    receipts: list[dict[str, Any]] = Field(default_factory=list)
    handoff: HandoffRecordModel | None = None


class InboundMessagePayload(BaseModel):
    event: str | None = None
    approval_id: str | None = None
    mode: str | None = None
    skill: str | None = None
    workflow_type: str | None = None
    message: str | None = None
    form_data: dict[str, Any] | None = None
    values: dict[str, Any] | None = None
