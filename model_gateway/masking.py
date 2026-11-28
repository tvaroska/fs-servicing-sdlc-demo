"""Pre-request and pre-log masking for the Model Gateway (Build Plan §3.4)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

# 13-19 digit PAN / card numbers (with optional spaces or hyphens)
_CARD_PAN_RE = re.compile(r"(?<![A-Za-z0-9])(?:\d[ -]*?){13,19}(?![A-Za-z0-9])")
# Internal account identifiers (`ACC-1001`) or full 8-17 digit account numbers
_ACCOUNT_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:ACC-\d{4,}|\d{8,17})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Internal customer identifiers (`CUST001`)
_CUSTOMER_ID_RE = re.compile(r"(?<![A-Za-z0-9])CUST\d{3,}(?![A-Za-z0-9])", re.IGNORECASE)


def mask_text(text: str) -> str:
    """Mask card PANs, full account numbers/`ACC-*`, and `CUST*`, preserving 4-digit handles."""
    if not text:
        return text
    masked = _CARD_PAN_RE.sub("[MASKED_CARD]", text)
    masked = _ACCOUNT_ID_RE.sub("[MASKED_ACCOUNT]", masked)
    masked = _CUSTOMER_ID_RE.sub("[MASKED_CUSTOMER]", masked)
    return masked


def mask_value(value: Any) -> Any:
    """Recursively mask strings inside dicts and lists."""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, Mapping):
        return {str(k): mask_value(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [mask_value(item) for item in value]
    return value


def mask_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return a deep-copied list of chat messages with all sensitive strings masked."""
    return [mask_value(dict(msg)) for msg in messages]
