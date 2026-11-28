"""Hash-chain computation and Ed25519 signing/verification across Records tables (§3.1)."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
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

TABLE_SIGNED_FIELDS: dict[str, tuple[str, ...]] = {
    "model_calls": (
        "id",
        "at",
        "request_id",
        "conversation_id",
        "trace_id",
        "agent",
        "model_alias",
        "model_upstream",
        "tool_calls",
        "status",
        "purged",
        "prompt_hash",
    ),
    "outside_calls": (
        "id",
        "at",
        "request_id",
        "conversation_id",
        "trace_id",
        "source_agent",
        "destination",
        "vendor_call_id",
        "field_names",
        "status_code",
    ),
    "agent_outbound": (
        "id",
        "at",
        "request_id",
        "conversation_id",
        "trace_id",
        "agent",
        "task_id",
        "mode",
        "skill",
        "status",
    ),
    "agent_inbound": (
        "id",
        "at",
        "request_id",
        "conversation_id",
        "agent",
        "task_id",
        "mode",
        "skill",
        "status",
    ),
    "notices": (
        "id",
        "notice_id",
        "at",
        "request_id",
        "customer_id",
        "channel",
        "destination",
        "subject",
        "body_hash",
    ),
    "retention_purges": (
        "id",
        "at",
        "cutoff",
        "purged_count",
    ),
}


def event_signing_payload(event: Mapping[str, Any]) -> dict[str, Any]:
    """Extract the canonical dictionary of fields covered by `hash` and `sig`."""
    return {field: event.get(field) for field in HASHED_EVENT_FIELDS}


def compute_event_hash(event: Mapping[str, Any]) -> str:
    """Compute SHA-256 hex digest over the canonical JSON of `event` (excluding `hash`/`sig`)."""
    return sha256_canonical(event_signing_payload(event))


def compute_prompt_hash(
    prompt_messages: Any,
    response_text: str | None,
) -> str:
    """Compute SHA-256 hex digest over `prompt_messages` and `response_text` at insert time."""
    return sha256_canonical(
        {
            "prompt_messages": prompt_messages,
            "response_text": response_text,
        }
    )


def compute_notice_body_hash(body: str) -> str:
    """Compute SHA-256 hex digest over a notice body at insert time."""
    return sha256_canonical({"body": body})


def compute_table_row_hash(table_name: str, row: Mapping[str, Any]) -> str:
    """Compute SHA-256 hex digest over a non-event ledger table row."""
    fields = TABLE_SIGNED_FIELDS[table_name]
    payload = {
        "table": table_name,
        **{field: row.get(field) for field in fields},
    }
    return sha256_canonical(payload)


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


def compute_side_table_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    max_id: int | None = None,
) -> dict[str, Any]:
    """Compute count, max row ID, and canonical hash digest for a signed ledger side table."""
    selected = [
        row for row in rows if max_id is None or int(row.get("id") or 0) <= max_id
    ]
    selected.sort(key=lambda r: int(r.get("id") or 0))
    return {
        "count": len(selected),
        "max_id": max((int(r.get("id") or 0) for r in selected), default=0),
        "digest": sha256_canonical(
            [[int(r.get("id") or 0), str(r.get("row_hash") or "")] for r in selected]
        ),
    }


def compute_side_table_summaries(
    table_rows_map: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """Compute deterministic anchor summaries across every signed ledger side table."""
    return {
        table_name: compute_side_table_summary(table_rows_map.get(table_name, []))
        for table_name in TABLE_SIGNED_FIELDS
    }


def verify_signed_table_rows(
    table_name: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    public_key_pem: bytes | None = None,
    allow_redacted_prompts: bool = False,
) -> list[str]:
    """Verify sequential IDs, `row_hash`, and Ed25519 `sig` across every row of a signed table."""
    errors: list[str] = []
    for idx, row in enumerate(rows, start=1):
        row_id = row.get("id")
        if row_id != idx:
            errors.append(f"{table_name} index {idx} has non-sequential id={row_id!r}")
        stored_hash = str(row.get("row_hash") or "")
        sig = str(row.get("sig") or "")
        if not stored_hash or not sig:
            errors.append(f"{table_name} id={row_id} missing row_hash or sig")
            continue
        recomputed = compute_table_row_hash(table_name, row)
        if recomputed != stored_hash:
            errors.append(
                f"{table_name} id={row_id} row_hash mismatch: "
                f"stored {stored_hash!r} != recomputed {recomputed!r}"
            )
        if not verify_event_signature(stored_hash, sig, public_key_pem=public_key_pem):
            errors.append(f"{table_name} id={row_id} Ed25519 signature verification failed")

        if (
            table_name == "model_calls"
            and not row.get("purged")
            and not (
                allow_redacted_prompts
                and row.get("prompt_messages") is None
                and row.get("response_text") is None
            )
        ):
            actual_phash = compute_prompt_hash(
                row.get("prompt_messages"),
                row.get("response_text"),
            )
            if actual_phash != str(row.get("prompt_hash") or ""):
                errors.append(f"model_calls id={row_id} prompt_hash mismatch")

        if table_name == "notices":
            body_val = str(row.get("body") or "")
            if "[REDACTED]" not in body_val:
                actual_bhash = compute_notice_body_hash(body_val)
                if actual_bhash != str(row.get("body_hash") or ""):
                    errors.append(f"notices id={row_id} body_hash mismatch")
    return errors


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
