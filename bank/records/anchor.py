"""Write-once chain head anchor log management (`data/anchors/anchors.log`)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bank.common.canonical import canonical_json
from bank.common.keys import REPO_ROOT


def get_anchor_log_path(anchor_path: Path | None = None) -> Path:
    """Resolve the write-once anchor log path (`FS_ANCHOR_LOG` or `data/anchors/anchors.log`)."""
    if anchor_path is not None:
        return anchor_path
    override = os.getenv("FS_ANCHOR_LOG") or os.getenv("FS_ANCHOR_PATH")
    if override:
        return Path(override)
    return REPO_ROOT / "data" / "anchors" / "anchors.log"


def append_anchor(
    *,
    seq: int,
    head_hash: str,
    sig: str,
    at: str | None = None,
    anchor_path: Path | None = None,
) -> dict[str, Any]:
    """Append a chain-head fingerprint line to the write-once anchor log."""
    path = get_anchor_log_path(anchor_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "seq": seq,
        "hash": head_hash,
        "sig": sig,
        "anchored_at": at or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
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


def verify_anchors_against_events(
    events: list[dict[str, Any]],
    *,
    anchor_path: Path | None = None,
) -> dict[str, Any]:
    """Verify that every recorded anchor matches the corresponding event in the ledger."""
    anchors = read_anchors(anchor_path)
    events_by_seq = {int(ev["seq"]): ev for ev in events if "seq" in ev}
    errors: list[str] = []
    for anchor in anchors:
        seq = int(anchor.get("seq", -1))
        expected_hash = str(anchor.get("hash") or "")
        expected_sig = str(anchor.get("sig") or "")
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
    }
