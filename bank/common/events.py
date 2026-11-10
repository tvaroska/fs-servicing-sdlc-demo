"""Shared typed audit event and ledger record models (Pass E1 Step 3.a).

Used by both writers (`RecordsClient`, `RecordsStore`) and the auditor
(`bank.records.auditor`) so field names (`required_steps` vs nonexistent
`outcome`, `"transfer"` vs `"transfer_balance"`) cannot drift.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

AuditEventType = Literal[
    "request_started",
    "plan_made",
    "policy_decided",
    "approval_requested",
    "consent_given",
    "otp_sent",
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

VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "request_started",
        "plan_made",
        "policy_decided",
        "approval_requested",
        "consent_given",
        "otp_sent",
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
    }
)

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


def expected_token_actions_for_receipt(receipt_action: str) -> frozenset[str]:
    """Return valid `token_issued.action` values that authorize `receipt_action`."""
    if receipt_action in RECEIPT_ACTION_TO_TOKEN_ACTIONS:
        return RECEIPT_ACTION_TO_TOKEN_ACTIONS[receipt_action]
    return frozenset({receipt_action})


class EventActor(BaseModel):
    """Bound actor descriptor on an audit trail event."""

    kind: Literal["service", "customer", "staff"]
    id: str


class PolicyDecidedEventData(BaseModel):
    """Typed `data` payload for `policy_decided` events."""

    action: str
    required_steps: list[str] = Field(default_factory=list)
    stopped: bool = False
    reasons: list[str] = Field(default_factory=list)
    callback_required: bool = False
    disclosure: str | None = None

    @property
    def requires_approval(self) -> bool:
        return (not self.stopped) and len(self.required_steps) > 0


class TokenIssuedEventData(BaseModel):
    """Typed `data` payload for `token_issued` events."""

    approval_id: str = ""
    jti: str
    action: str
    specialist: str | None = None
    values_hash: str | None = None


class StaffCallbackEventData(BaseModel):
    """Typed `data` payload for `staff_callback_logged` events."""

    approval_id: str = ""
    outcome: str
    notes: str | None = None


class StaffDecisionEventData(BaseModel):
    """Typed `data` payload for `staff_decision` events."""

    approval_id: str = ""
    decision: str
    reason: str | None = None
    callback: str | None = None


class ReceiptEventData(BaseModel):
    """Typed `data` payload for Core `receipt` events."""

    receipt_id: str
    action: str
    approval_jti: str | None = None
    customer_id: str | None = None
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    at: str | None = None


class AuditEventCreate(BaseModel):
    """Inbound payload for `POST /events` (`actor` and `at` are overwritten server-side)."""

    request_id: str
    conversation_id: str = "conv_system"
    trace_id: str = "00-00000000000000000000000000000000-0000000000000000-00"
    type: str
    actor: EventActor | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    versions: dict[str, Any] = Field(default_factory=dict)
    at: str | None = None


class AuditEventRecord(BaseModel):
    """Persisted signed and hash-chained row in `events`."""

    seq: int
    at: str
    request_id: str
    conversation_id: str
    trace_id: str
    type: str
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
