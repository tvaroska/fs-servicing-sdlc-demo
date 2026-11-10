"""Debit card cancellation and auditor card reconciliation for Core Banking."""

from __future__ import annotations

from typing import Any

from bank.common.approval import ApprovalClaims
from bank.common.store import StorageTransaction
from bank.core.auth import CoreAuthError
from bank.core.mutations import CoreRuleError, MutationOutcome, run_gated_mutation
from bank.core.store import CoreStore


async def cancel_customer_card(
    store: CoreStore,
    *,
    customer_id: str,
    card_id: str,
    approval_token: str | None,
    idempotency_step: str | None = "cancel_card",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Cancel the debit card linked in Core to the account closed under `(claims.jti, 'close')`."""

    async def _mutate(
        tx: StorageTransaction, claims: ApprovalClaims, _step: str
    ) -> MutationOutcome:
        card = await tx.select_one("cards", where={"card_id": card_id})
        if card is None or card.get("customer_id") != customer_id:
            raise CoreRuleError(
                "card_not_owned_or_missing",
                f"Card {card_id!r} is not owned by {customer_id}",
                status_code=403,
            )
        prior_close = await tx.select_one(
            "idempotency_steps", where={"jti": claims.jti, "step": "close"}
        )
        if prior_close is None or prior_close.get("values_hash") != claims.vals:
            raise CoreAuthError(
                "values_hash_mismatch",
                "Card cancellation requires a completed close step under the same token",
                status_code=403,
            )
        closed_acct_id = str(
            ((prior_close.get("receipt") or {}).get("before") or {}).get("account_id") or ""
        )
        if str(card.get("linked_account_id") or "") != closed_acct_id:
            raise CoreAuthError(
                "values_hash_mismatch",
                f"Card {card_id!r} is not linked to closed account {closed_acct_id!r}",
                status_code=403,
            )
        before_status = str(card.get("status") or "active")
        await tx.update_rows("cards", where={"card_id": card_id}, values={"status": "cancelled"})
        return MutationOutcome(
            receipt_action="cancel_card",
            before={"card_id": card_id, "status": before_status},
            after={"card_id": card_id, "status": "cancelled"},
        )

    return await run_gated_mutation(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="close_account",
        default_step="cancel_card",
        allowed_route_steps=frozenset({"cancel_card"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
        card_id=card_id,
        mutate_in_tx=_mutate,
    )


async def list_card_reconciliation(store: CoreStore) -> dict[str, Any]:
    """Return all cards and their statuses for auditor checks (`GET /reconciliation/cards`)."""
    cards = await store.backend.select_rows("cards", order_by="card_id")
    return {"cards": cards}
