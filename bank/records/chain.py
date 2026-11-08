"""Hash-chain computation and Ed25519 signing/verification for audit events (Build Plan §3.1)."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from bank.common.canonical import canonical_json, sha256_canonical
from bank.common.keys import load_private_key_pem, load_public_key_pem

GENESIS_HASH = "0" * 64

HASHED_EVENT_FIELDS: tuple[str, ...] = (
    "seq",
    "at",
    "request_id",
    "conversation_id",
    "trace_id",
    "type",
    "actor",
    "data",
    "versions",
    "prev_hash",
)


def event_signing_payload(event: Mapping[str, Any]) -> dict[str, Any]:
    """Extract the canonical dictionary of fields covered by `hash` and `sig`."""
    return {field: event.get(field) for field in HASHED_EVENT_FIELDS}


def compute_event_hash(event: Mapping[str, Any]) -> str:
    """Compute SHA-256 hex digest over the canonical JSON of `event` (excluding `hash`/`sig`)."""
    return sha256_canonical(event_signing_payload(event))


def sign_event_hash(event_hash: str, private_key_pem: bytes | None = None) -> str:
    """Sign `event_hash` with `records_signing.ed25519` and return base64url signature."""
    key_pem = private_key_pem or load_private_key_pem("records_signing")
    priv = serialization.load_pem_private_key(key_pem, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        msg = "records_signing key must be Ed25519PrivateKey"
        raise TypeError(msg)
    sig_bytes = priv.sign(event_hash.encode("ascii"))
    return base64.urlsafe_b64encode(sig_bytes).rstrip(b"=").decode("ascii")


def verify_event_signature(
    event_hash: str,
    signature_b64: str,
    public_key_pem: bytes | None = None,
) -> bool:
    """Verify `signature_b64` over `event_hash` using `records_signing.ed25519.pub`."""
    if not event_hash or not signature_b64:
        return False
    key_pem = public_key_pem or load_public_key_pem("records_signing")
    pub = serialization.load_pem_public_key(key_pem)
    if not isinstance(pub, Ed25519PublicKey):
        return False
    padding = "=" * (-len(signature_b64) % 4)
    try:
        sig_bytes = base64.urlsafe_b64decode(signature_b64 + padding)
        pub.verify(sig_bytes, event_hash.encode("ascii"))
    except (InvalidSignature, ValueError):
        return False
    return True


def verify_event_chain(
    events: list[dict[str, Any]],
    *,
    public_key_pem: bytes | None = None,
) -> dict[str, Any]:
    """Recompute every event hash, prev_hash link, sequence number, and Ed25519 signature."""
    expected_prev = GENESIS_HASH
    errors: list[str] = []
    for idx, ev in enumerate(events, start=1):
        seq = ev.get("seq")
        if seq != idx:
            errors.append(f"Event index {idx} has non-sequential seq={seq!r}")
        prev_hash = ev.get("prev_hash")
        if prev_hash != expected_prev:
            errors.append(
                f"Event seq={seq} prev_hash mismatch: got {prev_hash!r}, expected {expected_prev!r}"
            )
        recomputed_hash = compute_event_hash(ev)
        stored_hash = str(ev.get("hash") or "")
        if recomputed_hash != stored_hash:
            errors.append(
                f"Event seq={seq} hash mismatch: "
                f"stored {stored_hash!r} != recomputed {recomputed_hash!r}"
            )
        sig = str(ev.get("sig") or "")
        if not verify_event_signature(stored_hash, sig, public_key_pem=public_key_pem):
            errors.append(f"Event seq={seq} Ed25519 signature verification failed")
        expected_prev = stored_hash

    head_seq = events[-1]["seq"] if events else 0
    head_hash = events[-1]["hash"] if events else GENESIS_HASH
    return {
        "valid": len(errors) == 0,
        "event_count": len(events),
        "head_seq": head_seq,
        "head_hash": head_hash,
        "errors": errors,
        "canonical_head": canonical_json({"seq": head_seq, "hash": head_hash}),
    }
