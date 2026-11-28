"""Canonical JSON serialization, SHA-256 digests, and HMAC customer hashing."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from bank.common.keys import load_customer_hmac_key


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


def hmac_customer_id(
    customer_id: str,
    secret: str | None = None,
    *,
    secrets_dir: Path | None = None,
) -> str:
    """Hash a customer identifier with HMAC-SHA256 using `secrets/customer_hmac.key`."""
    if customer_id.startswith("cust_hmac_"):
        return customer_id
    raw_secret = secret if secret is not None else load_customer_hmac_key(secrets_dir)
    key = raw_secret.encode("utf-8")
    digest = hmac.new(key, customer_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"cust_hmac_{digest[:16]}"


_CUST_ID_EMBEDDED_RE = re.compile(r"(?<![A-Za-z0-9])CUST\d{3,}(?![A-Za-z0-9])", re.IGNORECASE)


def pseudonymize_audit_data(
    value: Any,
    *,
    secret: str | None = None,
    secrets_dir: Path | None = None,
) -> Any:
    """Recursively pseudonymize raw customer IDs (`CUST*` and customer fields) in audit payloads."""
    customer_keys = {
        "customer_id",
        "authenticated_customer",
        "target_customer",
    }
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str in customer_keys and isinstance(v, str) and v and v != "vendor_tokenized":
                out[key_str] = hmac_customer_id(v, secret=secret, secrets_dir=secrets_dir)
            else:
                out[key_str] = pseudonymize_audit_data(v, secret=secret, secrets_dir=secrets_dir)
        return out
    if isinstance(value, list):
        return [
            pseudonymize_audit_data(item, secret=secret, secrets_dir=secrets_dir) for item in value
        ]
    if isinstance(value, tuple):
        return [
            pseudonymize_audit_data(item, secret=secret, secrets_dir=secrets_dir) for item in value
        ]
    if isinstance(value, str):
        if _CUST_ID_EMBEDDED_RE.search(value):
            return _CUST_ID_EMBEDDED_RE.sub(
                lambda m: hmac_customer_id(
                    m.group(0).upper(), secret=secret, secrets_dir=secrets_dir
                ),
                value,
            )
        return value
    return value
