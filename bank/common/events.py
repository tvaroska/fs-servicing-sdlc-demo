"""Shared typed audit event and ledger record models.

Used by writers (`RecordsClient`, `RecordsStore`, `ControlPlaneStore`, `CoreStore`,
`SpecialistDispatcher`, `Egress`) and the auditor (`bank.records.auditor`) so event
names and payload fields cannot drift.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

AuditEventType = Literal[
    "request_started",
    "plan_made",
    "policy_decided",
    "approval_requested",
    "consent_given",
    "otp_sent",
    "otp_verified",
    "otp_failed",
    "otp_locked",
    "staff_callback_logged",
    "staff_decision",
    "token_issued",
    "agent_called",
    "agent_result",
    "receipt",
    "notice_sent",
    "handoff_opened",
    "fraud_case_opened",
    "blocked_attempt",
    "catalog_registered",
    "catalog_baseline_approved",
    "catalog_reviewed",
    "catalog_sent_back",
    "catalog_second_approval",
    "catalog_suspended",
    "anchor_written",
]

ZERO_APPROVAL_CORE_ACTIONS: frozenset[str] = frozenset({"mail_hold", "freeze_card"})

RECEIPT_ACTION_TO_TOKEN_ACTIONS: dict[str, frozenset[str]] = {
    "address_change": frozenset({"address_change"}),
    "open_account": frozenset({"open_account"}),
    "close_account": frozenset({"close_account"}),
    "replace_card": frozenset({"replace_card"}),
    "transfer": frozenset({"open_account", "close_account"}),
    "cancel_card": frozenset({"close_account"}),
    "mail_hold": frozenset(),
    "freeze_card": frozenset(),
}

RECEIPT_LIMITS_BY_TOKEN_ACTION: dict[str, tuple[int, dict[str, int]]] = {
    "address_change": (1, {"address_change": 1}),
    "open_account": (2, {"transfer": 1, "open_account": 1}),
    "close_account": (4, {"transfer": 2, "close_account": 1, "cancel_card": 1}),
    "replace_card": (1, {"replace_card": 1}),
    "freeze_card": (1, {"freeze_card": 1}),
    "mail_hold": (1, {"mail_hold": 1}),
}


def receipt_limits_for_token_action(token_action: str) -> tuple[int, Mapping[str, int]]:
    """Return `(max_total_receipts, max_per_receipt_action)` permitted for one `jti`."""
    if token_action in RECEIPT_LIMITS_BY_TOKEN_ACTION:
        return RECEIPT_LIMITS_BY_TOKEN_ACTION[token_action]
    return 1, {token_action: 1}


def expected_token_actions_for_receipt(receipt_action: str) -> frozenset[str]:
    """Return valid `token_issued.action` values that authorize `receipt_action`."""
    if receipt_action in RECEIPT_ACTION_TO_TOKEN_ACTIONS:
        return RECEIPT_ACTION_TO_TOKEN_ACTIONS[receipt_action]
    return frozenset({receipt_action})


class EventActor(BaseModel):
    """Bound actor descriptor on an audit trail event."""

    kind: Literal["service", "customer", "staff"]
    id: str


class RequestStartedEventData(BaseModel):
    channel: str
    skill: str | None = None


class PlanMadeEventData(BaseModel):
    actions: list[str] = Field(default_factory=list)


class PolicyDecidedEventData(BaseModel):
    action: str
    required_steps: list[str] = Field(default_factory=list)
    stopped: bool = False
    reasons: list[str] = Field(default_factory=list)
    callback_required: bool = False
    disclosure: str | None = None

    @property
    def requires_approval(self) -> bool:
        return (not self.stopped) and len(self.required_steps) > 0


class ApprovalRequestedEventData(BaseModel):
    approval_id: str
    action: str
    specialist: str
    required_steps: list[str] = Field(default_factory=list)
    reused_otp: bool = False
    reasons: list[str] = Field(default_factory=list)
    values_hash: str


class ConsentGivenEventData(BaseModel):
    approval_id: str
    action: str


class OtpSentEventData(BaseModel):
    approval_id: str
    action: str


class OtpVerifiedEventData(BaseModel):
    approval_id: str
    action: str


class OtpFailedEventData(BaseModel):
    approval_id: str
    attempt: int
    tries_left: int


class OtpLockedEventData(BaseModel):
    approval_id: str
    attempts: int
    handoff_id: str


class StaffCallbackEventData(BaseModel):
    approval_id: str = ""
    outcome: str
    notes: str | None = None


class StaffDecisionEventData(BaseModel):
    approval_id: str = ""
    decision: str
    reason: str | None = None
    callback: str | None = None


class TokenIssuedEventData(BaseModel):
    approval_id: str = ""
    jti: str
    action: str
    specialist: str | None = None
    values_hash: str | None = None


class AgentCalledEventData(BaseModel):
    agent: str
    skill: str
    mode: str


class AgentResultEventData(BaseModel):
    agent: str
    skill: str
    mode: str
    status: str
    code: str | None = None


class ReceiptEventData(BaseModel):
    receipt_id: str
    action: str
    approval_jti: str | None = None
    customer_id: str | None = None
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    at: str | None = None


class NoticeSentEventData(BaseModel):
    notice_id: str
    customer_id: str
    channel: str
    subject: str


class HandoffOpenedEventData(BaseModel):
    handoff_id: str
    tag: str
    customer_id: str | None = None
    approval_id: str | None = None
    summary: str | None = None


class BlockedAttemptEventData(BaseModel):
    reason: str | None = None
    code: str | None = None
    message: str | None = None
    customer_id: str | None = None
    action: str | None = None
    skill: str | None = None
    agent: str | None = None
    jti: str | None = None
    step: str | None = None
    detail: str | None = None
    required_scope: str | None = None
    authenticated_customer: str | None = None
    target_customer: str | None = None
    approval_id: str | None = None
    funding_account_id: str | None = None
    from_account_id: str | None = None
    to_account_id: str | None = None
    account_id: str | None = None
    card_id: str | None = None
    catalog_status: str | None = None
    source_agent: str | None = None
    destination: str | None = None
    over_shared_fields: list[str] | None = None


class CatalogRegisteredEventData(BaseModel):
    agent: str
    kind: str
    card_sha: str
    status: str
    image_digest: str | None = None
    version: str | None = None


class CatalogBaselineApprovedEventData(BaseModel):
    agent: str
    kind: str
    card_sha: str
    image_digest: str
    approved_scopes: dict[str, list[str]] = Field(default_factory=dict)


class CatalogReviewedEventData(BaseModel):
    agent: str
    decision: str
    reviewer: str
    card_sha: str
    image_digest: str
    broad_personal_data: bool = False
    approved_scopes: dict[str, list[str]] = Field(default_factory=dict)


class CatalogSentBackEventData(BaseModel):
    agent: str
    reason: str
    broad_personal_data: bool = False


class CatalogSecondApprovalEventData(BaseModel):
    agent: str
    status: str
    reviewer: str
    second_approver: str
    card_sha: str
    image_digest: str


class CatalogSuspendedEventData(BaseModel):
    agent: str
    reason: str
    revoked_key_hashes: list[str] = Field(default_factory=list)


class AnchorWrittenEventData(BaseModel):
    anchored_seq: int
    anchored_hash: str


def serialize_event_data(data: BaseModel | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(data, BaseModel):
        return data.model_dump(mode="json", exclude_none=True)
    return dict(data)


class AuditEventCreate(BaseModel):
    """Inbound payload for `POST /events` (`actor` and `at` are overwritten server-side)."""

    request_id: str
    conversation_id: str = "conv_system"
    trace_id: str = "00-00000000000000000000000000000000-0000000000000000-00"
    type: AuditEventType
    actor: EventActor | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    versions: dict[str, Any] = Field(default_factory=dict)
    at: str | None = None

    @field_validator("data", mode="before")
    @classmethod
    def _coerce_event_data(cls, value: Any) -> dict[str, Any]:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json", exclude_none=True)
        if isinstance(value, Mapping):
            return dict(value)
        msg = "Event data must be a mapping or typed event data model"
        raise TypeError(msg)


class AuditEventRecord(BaseModel):
    """Persisted signed and hash-chained row in `events`."""

    seq: int
    at: str
    request_id: str
    conversation_id: str
    trace_id: str
    type: AuditEventType
    actor: EventActor
    data: dict[str, Any]
    versions: dict[str, Any]
    prev_hash: str
    hash: str
    sig: str


class ModelCallWrite(BaseModel):
    """Inbound payload for `POST /model-calls`."""

    request_id: str
    conversation_id: str = "conv_unknown"
    trace_id: str = ""
    agent: str
    model_alias: str = "fs-default"
    model_upstream: str = "scripted"
    prompt_messages: list[dict[str, Any]] | None = None
    response_text: str | None = None
    tool_calls: list[str] = Field(default_factory=list)
    status: str = "success"


class ModelCallRecord(BaseModel):
    """Persisted signed row in `model_calls`."""

    id: int
    at: str
    request_id: str
    conversation_id: str
    trace_id: str
    agent: str
    model_alias: str
    model_upstream: str
    prompt_messages: list[dict[str, Any]] | None = None
    response_text: str | None = None
    tool_calls: list[str] = Field(default_factory=list)
    status: str
    purged: bool = False
    prompt_hash: str
    row_hash: str
    sig: str


class OutsideCallWrite(BaseModel):
    """Inbound payload for `POST /outside-calls`."""

    request_id: str
    conversation_id: str = "conv_unknown"
    trace_id: str = ""
    source_agent: str = "orchestrator"
    destination: str
    vendor_call_id: str = ""
    vcall_id: str = ""
    skill: str = ""
    field_names: list[str] = Field(default_factory=list)
    status_code: int = 200


class OutsideCallRecord(BaseModel):
    """Persisted signed row in `outside_calls`."""

    id: int
    at: str
    request_id: str
    conversation_id: str
    trace_id: str
    source_agent: str
    destination: str
    vendor_call_id: str
    field_names: list[str]
    status_code: int
    row_hash: str
    sig: str


class AgentOutboundWrite(BaseModel):
    """Inbound payload for `POST /agent-outbound`."""

    request_id: str
    conversation_id: str = "conv_unknown"
    trace_id: str = ""
    agent: str
    task_id: str = ""
    mode: str
    skill: str
    status: str


class AgentOutboundRecord(BaseModel):
    """Persisted signed row in `agent_outbound`."""

    id: int
    at: str
    request_id: str
    conversation_id: str
    trace_id: str
    agent: str
    task_id: str
    mode: str
    skill: str
    status: str
    row_hash: str
    sig: str


class AgentInboundWrite(BaseModel):
    """Inbound payload for `POST /agent-inbound`."""

    request_id: str
    conversation_id: str = "conv_unknown"
    agent: str = ""
    task_id: str = ""
    mode: str
    skill: str
    status: str


class AgentInboundRecord(BaseModel):
    """Persisted signed row in `agent_inbound`."""

    id: int
    at: str
    request_id: str
    conversation_id: str
    agent: str
    task_id: str
    mode: str
    skill: str
    status: str
    row_hash: str
    sig: str


class NoticeWrite(BaseModel):
    """Inbound payload for `POST /notices`."""

    notice_id: str | None = None
    request_id: str
    customer_id: str
    channel: str
    destination: str
    subject: str
    body: str


class NoticeRecord(BaseModel):
    """Persisted signed row in `notices`."""

    id: int
    notice_id: str
    at: str
    request_id: str
    customer_id: str
    channel: str
    destination: str
    subject: str
    body: str
    row_hash: str
    sig: str
