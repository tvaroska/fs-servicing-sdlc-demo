"""Identifier generators and HTTP/A2A metadata header contracts (Build Plan §2.1)."""

from __future__ import annotations

import json
import secrets

try:
    from ulid import ULID
except ImportError:  # pragma: no cover - fallback inside standalone LiteLLM image
    ULID = None  # type: ignore[assignment,misc]

HEADER_REQUEST_ID = "x-fs-request-id"
HEADER_CONVERSATION_ID = "x-fs-conversation-id"
HEADER_TRACEPARENT = "traceparent"
HEADER_IDENTITY = "x-fs-identity"
HEADER_AGENT_IDENTITY = "x-fs-agent-identity"
HEADER_APPROVAL = "x-fs-approval"
HEADER_AGENT_KEY = "x-fs-agent-key"
HEADER_SERVICE_KEY = "x-fs-service-key"
HEADER_EGRESS_KEY = "x-fs-egress-key"
HEADER_VENDOR_CALL_ID = "x-vendor-call-id"
HEADER_IDEMPOTENCY_STEP = "x-fs-idempotency-step"
HEADER_LITELLM_METADATA = "x-litellm-spend-logs-metadata"

META_IDENTITY = "fs.identity"
META_APPROVAL = "fs.approval"
META_REQUEST_ID = "fs.request_id"
META_CONVERSATION_ID = "fs.conversation_id"
META_VENDOR_CALL_ID = "vendor.call_id"


def _ulid_str() -> str:
    if ULID is not None:
        return str(ULID()).lower()
    return secrets.token_hex(13)


def new_request_id() -> str:
    """Mint a request identifier (`req_<ulid>`)."""
    return f"req_{_ulid_str()}"


def new_conversation_id() -> str:
    """Mint a conversation identifier (`conv_<ulid>`)."""
    return f"conv_{_ulid_str()}"


def new_vendor_call_id() -> str:
    """Mint an opaque vendor call identifier (`vcall_<ulid>`)."""
    return f"vcall_{_ulid_str()}"


def new_approval_id() -> str:
    """Mint a single-action approval identifier (`appr_<ulid>`)."""
    return f"appr_{_ulid_str()}"


def new_receipt_id() -> str:
    """Mint a core-banking receipt identifier (`rcpt_<ulid>`)."""
    return f"rcpt_{_ulid_str()}"


def new_handoff_id() -> str:
    """Mint a staff queue handoff identifier (`hoff_<ulid>`)."""
    return f"hoff_{_ulid_str()}"


def new_notice_id() -> str:
    """Mint a customer notice identifier (`ntc_<ulid>`)."""
    return f"ntc_{_ulid_str()}"


def build_litellm_metadata_header(
    request_id: str,
    conversation_id: str,
    agent: str,
) -> dict[str, str]:
    """Build the `x-litellm-spend-logs-metadata` header for model gateway calls."""
    payload = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "agent": agent,
    }
    return {HEADER_LITELLM_METADATA: json.dumps(payload, separators=(",", ":"), sort_keys=True)}
