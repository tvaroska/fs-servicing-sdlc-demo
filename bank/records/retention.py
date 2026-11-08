"""90-day retention purge for model prompts and responses (`Build Plan §3.1`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from bank.records.store import RecordsStore

DEFAULT_PROMPT_RETENTION_DAYS = 90


async def purge_expired_prompts(
    store: RecordsStore,
    *,
    retention_days: int = DEFAULT_PROMPT_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Redact `prompt_messages` and `response_text` on `model_calls` older than `retention_days`.

    Note: This redacts only the transient prompt/response columns in `model_calls` while
    preserving the call metadata row and never touching the signed `events` ledger.
    """
    reference_now = now or datetime.now(UTC)
    cutoff = reference_now - timedelta(days=retention_days)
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
            await store.backend.update_rows(
                "model_calls",
                where={"id": row["id"]},
                values={
                    "prompt_messages": None,
                    "response_text": None,
                    "purged": True,
                },
            )
            purged_count += 1
    return purged_count
