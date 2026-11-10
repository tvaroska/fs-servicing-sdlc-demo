"""Write-once chain head anchor log management (`data/anchors/anchors.log`)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bank.common.canonical import canonical_json
from bank.common.keys import REPO_ROOT, load_private_key_pem, load_public_key_pem
from bank.records.chain import sign_event_hash, verify_event_signature

ANCHOR_MAX_UNANCHORED_AGE = timedelta(days=1)


def get_anchor_log_path(anchor_path: Path | None = None) -> Path:
    """Resolve the write-once anchor log path (`FS_ANCHOR_LOG` or `data/anchors/anchors.log`)."""
    if anchor_path is not None:
        return anchor_path
    override = os.getenv("FS_ANCHOR_LOG") or os.getenv("FS_ANCHOR_PATH")
    if override:
        return Path(override)
    return REPO_ROOT / "data" / "anchors" / "anchors.log"


def compute_anchor_digest(seq: int, head_hash: str, anchored_at: str) -> str:
    """Compute SHA-256 digest signed by the dedicated `anchor_writer` Ed25519 key."""
    payload = canonical_json({"anchored_at": anchored_at, "hash": head_hash, "seq": seq})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def append_anchor(
    *,
    seq: int,
    head_hash: str,
    sig: str,
    at: str | None = None,
    anchor_path: Path | None = None,
    anchor_private_key_pem: bytes | None = None,
    secrets_dir: Path | None = None,
) -> dict[str, Any]:
    """Sign with `anchor_writer.ed25519` and append a chain-head line to `anchors.log`."""
    path = get_anchor_log_path(anchor_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    anchored_at = at or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    priv_pem = anchor_private_key_pem or load_private_key_pem("anchor_writer", secrets_dir)
    anchor_digest = compute_anchor_digest(seq, head_hash, anchored_at)
    anchor_sig = sign_event_hash(anchor_digest, private_key_pem=priv_pem)
    entry = {
        "seq": seq,
        "hash": head_hash,
        "sig": sig,
        "anchor_sig": anchor_sig,
        "anchored_at": anchored_at,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(canonical_json(entry) + "\n")
    return entry


def read_anchors(anchor_path: Path | None = None) -> list[dict[str, Any]]:
    """Read all anchor entries from `anchors.log`."""
    path = get_anchor_log_path(anchor_path)
    if not path.is_file():
        return []
    anchors: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        anchors.append(json.loads(line))
    return anchors


def _parse_iso_utc(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def verify_anchors_against_events(
    events: list[dict[str, Any]],
    *,
    anchor_path: Path | None = None,
    public_key_pem: bytes | None = None,
    anchor_public_key_pem: bytes | None = None,
    secrets_dir: Path | None = None,
    now: datetime | None = None,
    require_anchor: bool = False,
) -> dict[str, Any]:
    """Verify `records` + `anchor_writer` signatures, event matches, and <= 24h freshness."""
    anchors = read_anchors(anchor_path)
    events_by_seq = {int(ev["seq"]): ev for ev in events if "seq" in ev}
    errors: list[str] = []
    reference_now = now or datetime.now(UTC)

    if not anchors:
        if require_anchor:
            errors.append("No anchors found in anchor log")
        if events:
            oldest = min(
                (_parse_iso_utc(str(ev.get("at") or "")) for ev in events),
                key=lambda d: d or reference_now,
                default=None,
            )
            if oldest is not None and (reference_now - oldest) > ANCHOR_MAX_UNANCHORED_AGE:
                errors.append(
                    "Zero daily anchors recorded while audit events are older than 24 hours"
                )
    else:
        newest_dt = _parse_iso_utc(str(anchors[-1].get("anchored_at") or ""))
        if newest_dt is None or (reference_now - newest_dt) > ANCHOR_MAX_UNANCHORED_AGE:
            errors.append("Latest anchor is older than 24 hours")

    writer_pub_pem: bytes | None = anchor_public_key_pem
    if anchors and writer_pub_pem is None:
        writer_pub_pem = load_public_key_pem("anchor_writer", secrets_dir)

    for anchor in anchors:
        seq = int(anchor.get("seq", -1))
        expected_hash = str(anchor.get("hash") or "")
        expected_sig = str(anchor.get("sig") or "")
        anchored_at = str(anchor.get("anchored_at") or "")
        anchor_sig = str(anchor.get("anchor_sig") or "")
        if not verify_event_signature(
            expected_hash, expected_sig, public_key_pem=public_key_pem
        ):
            errors.append(f"Anchor at seq={seq} failed records Ed25519 signature verification")
            continue
        digest = compute_anchor_digest(seq, expected_hash, anchored_at)
        if not anchor_sig or not verify_event_signature(
            digest, anchor_sig, public_key_pem=writer_pub_pem
        ):
            errors.append(
                f"Anchor at seq={seq} failed anchor_writer Ed25519 signature verification"
            )
            continue
        if seq == 0:
            continue
        ev = events_by_seq.get(seq)
        if ev is None:
            errors.append(
                f"Anchor at seq={seq} (hash={expected_hash!r}) is missing from events table "
                "(chain truncated/rewritten)"
            )
            continue
        if ev.get("hash") != expected_hash or ev.get("sig") != expected_sig:
            errors.append(
                f"Anchor mismatch at seq={seq}: anchor=({expected_hash!r}, {expected_sig!r}) "
                f"vs event=({ev.get('hash')!r}, {ev.get('sig')!r})"
            )

    return {
        "anchors_checked": len(anchors),
        "anchors_valid": len(errors) == 0,
        "anchor_errors": errors,
        "error": "; ".join(errors) if errors else None,
    }
