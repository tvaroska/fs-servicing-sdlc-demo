"""90-day server-time retention purge for model prompts and responses (`Build Plan §3.1`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from bank.records.chain import compute_table_row_hash, sign_event_hash
from bank.records.store import RecordsStore

DEFAULT_PROMPT_RETENTION_DAYS = 90


async def purge_expired_prompts(store: RecordsStore) -> int:
    """Redact `prompt_messages` and `response_text` on `model_calls` older than 90 days.

    Uses server time (`store.now_utc()`) and the fixed 90-day retention policy only
    (no caller-chosen timestamp or retention window override).
    """
    reference_now = store.now_utc()
    cutoff = reference_now - timedelta(days=DEFAULT_PROMPT_RETENTION_DAYS)
    rows = await store.backend.select_rows("model_calls", order_by="id")
    purged_count = 0
    for row in rows:
        if row.get("purged"):
            continue
        raw_at = str(row.get("at") or "")
        try:
            parsed_at = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed_at.tzinfo is None:
            parsed_at = parsed_at.replace(tzinfo=UTC)
        if parsed_at <= cutoff:
            updated_row = {
                **row,
                "prompt_messages": None,
                "response_text": None,
                "purged": True,
            }
            new_hash = compute_table_row_hash("model_calls", updated_row)
            new_sig = sign_event_hash(new_hash, private_key_pem=store._private_key_pem)
            await store.backend.update_rows(
                "model_calls",
                where={"id": row["id"]},
                values={
                    "prompt_messages": None,
                    "response_text": None,
                    "purged": True,
                    "row_hash": new_hash,
                    "sig": new_sig,
                },
            )
            purged_count += 1
    await store._insert_signed_row(
        "retention_purges",
        {
            "at": reference_now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "cutoff": cutoff.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "purged_count": purged_count,
        },
    )
    return purged_count
