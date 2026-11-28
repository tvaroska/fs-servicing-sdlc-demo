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
) -> dict[str, Any]:
    """Validate a 1-90 day mail hold window and persist a receipt (`no approval token required`)."""
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except ValueError as exc:
        raise CoreRuleError(
            "invalid_date",
            f"Dates must be valid ISO-8601 (YYYY-MM-DD): {exc}",
        ) from exc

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

    hold_id = f"hold_{_ulid_str()}"
    async with store.backend.transaction() as tx:
        hold_row = await tx.insert_row(
            "mail_holds",
            {
                "hold_id": hold_id,
                "customer_id": customer_id,
                "start_date": start_date,
                "end_date": end_date,
                "days": days,
                "created_at": utc_now_iso(),
            },
        )
        receipt = build_receipt(
            action="mail_hold",
            customer_id=customer_id,
            before={"active_mail_hold": None},
            after={"active_mail_hold": hold_row},
            approval_jti=None,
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

    await store.flush_outbox()
    return receipt
