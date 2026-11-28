"""Mail hold domain mutation (`1-90` day window, zero approval token required)."""

from __future__ import annotations

from datetime import date
from typing import Any

from bank.common.events import ReceiptEventData
from bank.common.ids import _ulid_str
from bank.core.mutations import CoreRuleError, build_receipt
from bank.core.store import CoreStore, utc_now_iso


async def create_mail_hold(
    store: CoreStore,
    *,
    customer_id: str,
    start_date: str,
    end_date: str,
    request_id: str = "req_core",
    idempotency_key: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Validate a 1-90 day future mail hold window and persist an idempotent receipt."""
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except ValueError as exc:
        raise CoreRuleError(
            "invalid_date",
            f"Dates must be valid ISO-8601 (YYYY-MM-DD): {exc}",
        ) from exc

    ref_today = today if today is not None else date.today()
    if start < ref_today:
        raise CoreRuleError(
            "past_start_date",
            f"Mail hold start_date ({start_date}) cannot be in the past "
            f"(today is {ref_today.isoformat()})",
        )

    days = (end - start).days
    if days < 1:
        raise CoreRuleError(
            "invalid_hold_duration",
            "Mail hold end_date must be at least 1 day after start_date",
        )
    if days > 90:
        raise CoreRuleError(
            "hold_exceeds_max_days",
            f"Mail hold duration ({days} days) cannot exceed 90 days",
        )

    eff_key = (idempotency_key or "").strip() or f"{start_date}:{end_date}"
    hold_id = f"hold_{_ulid_str()}"
    async with store.backend.transaction() as tx:
        existing = await tx.select_one(
            "mail_holds",
            where={"customer_id": customer_id, "idempotency_key": eff_key},
        )
        if existing is None and not (idempotency_key or "").strip():
            existing = await tx.select_one(
                "mail_holds",
                where={
                    "customer_id": customer_id,
                    "start_date": start_date,
                    "end_date": end_date,
                },
            )
        if existing is not None and isinstance(existing.get("receipt"), dict):
            cached_receipt = dict(existing["receipt"])
        else:
            created_at = utc_now_iso()
            hold_public = {
                "hold_id": hold_id,
                "customer_id": customer_id,
                "start_date": start_date,
                "end_date": end_date,
                "days": days,
                "created_at": created_at,
            }
            receipt = build_receipt(
                action="mail_hold",
                customer_id=customer_id,
                before={"active_mail_hold": None},
                after={"active_mail_hold": hold_public},
                approval_jti=None,
            )
            await tx.insert_row(
                "mail_holds",
                {
                    **hold_public,
                    "idempotency_key": eff_key,
                    "receipt": receipt,
                },
            )
            await tx.insert_row("receipts", receipt)
            await store.enqueue_outbox_in_tx(
                tx,
                kind="receipt_event",
                dedupe_key=f"receipt:{receipt['receipt_id']}",
                request_id=request_id,
                payload=ReceiptEventData.model_validate(receipt).model_dump(
                    mode="json", exclude_none=True
                ),
            )
            cached_receipt = receipt

    await store.flush_outbox()
    return cached_receipt
