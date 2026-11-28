"""Shared gated-mutation envelope, receipt builder, and balance check for Core Banking."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from bank.common.approval import ApprovalClaims
from bank.common.events import BlockedAttemptEventData, ReceiptEventData
from bank.common.ids import new_receipt_id
from bank.common.servicing import ReceiptModel
from bank.common.store import StorageTransaction
from bank.core.auth import (
    CoreAuthError,
    check_idempotency_in_tx,
    record_idempotency_in_tx,
    verify_approval_envelope,
    verify_executed_values_hash,
)
from bank.core.handles import resolve_customer_account
from bank.core.store import CoreStore, utc_now_iso

MIN_OPENING_DEPOSIT = Decimal("25.00")


class CoreRuleError(ValueError):
    """Raised when a Core Banking business rule refuses a request."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


class MutationOutcome(BaseModel):
    """Domain state delta produced inside a `run_gated_mutation` transaction."""

    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    receipt_action: str | None = None
    vals_hash: str | None = None
    notice: dict[str, Any] | None = None


MutationCallback = Callable[
    [StorageTransaction, ApprovalClaims, str],
    Awaitable[MutationOutcome],
]


def build_receipt(
    *,
    action: str,
    customer_id: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    approval_jti: str | None,
) -> dict[str, Any]:
    receipt = ReceiptModel(
        receipt_id=new_receipt_id(),
        action=action,
        customer_id=customer_id,
        before=dict(before),
        after=dict(after),
        at=utc_now_iso(),
        approval_jti=approval_jti,
    )
    return receipt.model_dump(mode="json")


def ensure_sufficient_funds(
    *,
    available: Decimal,
    requested: Decimal,
    label: str,
) -> Decimal:
    """Enforce `requested <= available`, computing a `10x` typo suggestion on refusal."""
    if requested > available:
        tenth = requested / Decimal("10")
        suggested = str(tenth.quantize(Decimal("0.01"))) if tenth <= available else None
        raise CoreRuleError(
            "insufficient_funds",
            f"{label} ${requested:,.2f} exceeds available balance ${available:,.2f}",
            status_code=400,
            details={
                "available_balance": str(available),
                "requested_amount": str(requested),
                "suggested_amount": suggested,
            },
        )
    return (available - requested).quantize(Decimal("0.01"))


async def require_owned_account(
    store: CoreStore,
    *,
    customer_id: str,
    account_ref: str,
    reason_code: str,
    message: str,
    request_id: str,
    require_open: bool = True,
    blocked_fields: BlockedAttemptEventData | None = None,
) -> dict[str, Any]:
    """Resolve a customer-owned account outside a transaction or log `blocked_attempt`."""
    resolved = await resolve_customer_account(store, customer_id, account_ref)
    if resolved is None or (require_open and resolved.get("status") != "open"):
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=blocked_fields
            or BlockedAttemptEventData(reason=reason_code, customer_id=customer_id),
        )
        raise CoreRuleError(reason_code, message, status_code=403)
    return resolved


async def _execute_mutation_tx(
    store: CoreStore,
    *,
    claims: ApprovalClaims,
    step_key: str,
    explicit: bool,
    vals_hash: str,
    expected_action: str,
    customer_id: str,
    request_id: str,
    mutate_in_tx: MutationCallback,
) -> tuple[dict[str, Any], MutationOutcome | None, bool]:
    async with store.backend.transaction() as tx:
        cached = await check_idempotency_in_tx(
            tx, jti=claims.jti, step_key=step_key, explicit=explicit, vals_hash=vals_hash
        )
        if cached is not None:
            return cached, None, True
        outcome = await mutate_in_tx(tx, claims, step_key)
        receipt = build_receipt(
            action=outcome.receipt_action or expected_action,
            customer_id=customer_id,
            before=outcome.before,
            after=outcome.after,
            approval_jti=claims.jti,
        )
        await tx.insert_row("receipts", receipt)
        await record_idempotency_in_tx(
            tx,
            jti=claims.jti,
            step_key=step_key,
            explicit=explicit,
            vals_hash=outcome.vals_hash or vals_hash,
            receipt=receipt,
        )
        receipt_id = str(receipt["receipt_id"])
        if outcome.notice is not None:
            notice_payload = dict(outcome.notice)
            notice_payload.setdefault("notice_id", f"ntc_{receipt_id}")
            await store.enqueue_outbox_in_tx(
                tx,
                kind="notice",
                dedupe_key=f"notice:{receipt_id}",
                request_id=request_id,
                payload=notice_payload,
            )
        await store.enqueue_outbox_in_tx(
            tx,
            kind="receipt_event",
            dedupe_key=f"receipt:{receipt_id}",
            request_id=request_id,
            payload=ReceiptEventData.model_validate(receipt).model_dump(
                mode="json", exclude_none=True
            ),
        )
        return receipt, outcome, False


async def run_gated_mutation(
    store: CoreStore,
    *,
    approval_token: str | None,
    agent_name: str,
    customer_id: str,
    expected_action: str,
    default_step: str,
    allowed_route_steps: frozenset[str],
    idempotency_step: str | None,
    request_id: str,
    mutate_in_tx: MutationCallback,
    envelope_values: Mapping[str, Any] | None = None,
    executed_values: Mapping[str, Any] | None = None,
    card_id: str | None = None,
) -> dict[str, Any]:
    """Verify approval envelope, run `(jti, step)` idempotent tx, and emit receipt/notices."""
    claims, step_key, explicit = await verify_approval_envelope(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action=expected_action,
        default_step=default_step,
        allowed_route_steps=allowed_route_steps,
        idempotency_step=idempotency_step,
        expected_values=envelope_values,
        request_id=request_id,
    )
    vals_hash = (
        await verify_executed_values_hash(
            store,
            claims=claims,
            executed_values=executed_values,
            customer_id=customer_id,
            action=expected_action,
            request_id=request_id,
        )
        if executed_values is not None
        else claims.vals
    )

    try:
        receipt, _, _ = await _execute_mutation_tx(
            store,
            claims=claims,
            step_key=step_key,
            explicit=explicit,
            vals_hash=vals_hash,
            expected_action=expected_action,
            customer_id=customer_id,
            request_id=request_id,
            mutate_in_tx=mutate_in_tx,
        )
    except (CoreAuthError, CoreRuleError) as exc:
        if isinstance(exc, CoreAuthError) or exc.status_code == 403:
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(
                    reason=exc.code,
                    customer_id=customer_id,
                    action=expected_action,
                    card_id=card_id,
                    jti=claims.jti,
                ),
            )
        raise

    await store.flush_outbox()
    return receipt
