"""Canonical JSON serialization, SHA-256 digests, and HMAC customer hashing."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

_DEFAULT_HMAC_KEY = "springfield-log-hmac-v1"


def canonicalize_value(value: Any) -> Any:
    """Normalize arbitrary Python/Pydantic objects for canonical JSON hashing.

    Rules (Build Plan §2.3):
    - Mapping keys sorted lexicographically as strings.
    - Decimal values must be finite and are formatted with 2 decimal places.
    - date/datetime values are formatted as ISO-8601 strings.
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            msg = f"Non-finite Decimal cannot be canonicalized: {value!r}"
            raise ValueError(msg)
        return str(value.quantize(Decimal("0.01")))
    if isinstance(value, float):
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            msg = f"Invalid float for canonical JSON: {value!r}"
            raise ValueError(msg) from exc
        if not dec.is_finite():
            msg = f"Non-finite float cannot be canonicalized: {value!r}"
            raise ValueError(msg)
        return str(dec.quantize(Decimal("0.01")))
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return canonicalize_value(value.model_dump(mode="python"))
    if isinstance(value, Mapping):
        return {
            str(k): canonicalize_value(v)
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [canonicalize_value(item) for item in value]
    return str(value)


def canonical_json(obj: Any) -> str:
    """Return canonical JSON string (sorted keys, no whitespace, normalized decimals/dates)."""
    normalized = canonicalize_value(obj)
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_canonical(obj: Any) -> str:
    """Return hex SHA-256 digest of the canonical JSON of `obj`."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def hmac_customer_id(customer_id: str, secret: str | None = None) -> str:
    """Hash a customer identifier with HMAC-SHA256 for privacy-safe application logs."""
    raw_secret = secret or os.getenv("FS_LOG_HMAC_SECRET") or _DEFAULT_HMAC_KEY
    key = raw_secret.encode("utf-8")
    digest = hmac.new(key, customer_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"cust_hmac_{digest[:16]}"
