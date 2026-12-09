"""Account transfer and closure domain mutations (`close_account`) for Core Banking."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from bank.common.approval import ApprovalClaims, compute_values_hash
from bank.common.events import BlockedAttemptEventData
from bank.common.money import MoneyError, parse_money
from bank.common.store import StorageTransaction
from bank.core.auth import CoreAuthError
from bank.core.mutations import (
    CoreRuleError,
    MutationOutcome,
    ensure_sufficient_funds,
    require_owned_account,
    run_gated_mutation,
)
from bank.core.store import CoreStore


async def _resolve_account_in_tx(
    tx: StorageTransaction, customer_id: str, account_ref: str
) -> dict[str, Any] | None:
    target = account_ref.strip()
    if not target:
        return None
    accounts = await tx.select_rows(
        "accounts", where={"customer_id": customer_id}, order_by="account_id"
    )
    lower = target.lower()
    for acc in accounts:
        acc_id = str(acc["account_id"])
        acc_type = str(acc["type"]).lower()
        last4 = acc_id[-4:]
        if (
            target == acc_id
            or lower == f"{acc_type} ending {last4}"
            or lower == f"acct_{acc_type[:3]}_{last4}"
            or lower.endswith(last4)
        ):
            return acc
    return None


async def _transfer_balances_in_tx(
    tx: StorageTransaction,
    *,
    jti: str,
    step_key: str,
    src_id: str,
    dst_id: str,
    transfer_amount: Decimal,
) -> MutationOutcome:
    if step_key == "compensate_transfer":
        prior_tx = await tx.select_one("idempotency_steps", where={"jti": jti, "step": "transfer"})
        prior_close = await tx.select_one("idempotency_steps", where={"jti": jti, "step": "close"})
        if prior_tx is None or prior_close is not None:
            raise CoreRuleError(
                "invalid_compensation_state",
                "Compensation requires a completed transfer and an unclosed account",
                status_code=409,
            )
    if src_id == dst_id:
        raise CoreRuleError(
            "self_transfer_not_allowed",
            "Source and destination accounts must differ",
            status_code=400,
        )
    source = await tx.select_one("accounts", where={"account_id": src_id})
    dest = await tx.select_one("accounts", where={"account_id": dst_id})
    if (
        source is None
        or dest is None
        or source.get("status") != "open"
        or dest.get("status") != "open"
    ):
        raise CoreRuleError("account_not_open", "Both source and destination accounts must be open")
    source_bal = parse_money(source["balance"], allow_zero=True, field_name="source_balance")
    dest_bal = parse_money(dest["balance"], allow_zero=True, field_name="dest_balance")
    new_src = ensure_sufficient_funds(
        available=source_bal, requested=transfer_amount, label="Requested transfer"
    )
    new_dst = (dest_bal + transfer_amount).quantize(Decimal("0.01"))
    await tx.update_rows("accounts", where={"account_id": src_id}, values={"balance": str(new_src)})
    await tx.update_rows("accounts", where={"account_id": dst_id}, values={"balance": str(new_dst)})
    return MutationOutcome(
        receipt_action="transfer",
        before={
            "from_account_id": src_id,
            "from_balance": str(source_bal),
            "to_account_id": dst_id,
            "to_balance": str(dest_bal),
        },
        after={
            "from_account_id": src_id,
            "from_balance": str(new_src),
            "to_account_id": dst_id,
            "to_balance": str(new_dst),
            "transferred": str(transfer_amount),
        },
    )


async def transfer_between_accounts(
    store: CoreStore,
    *,
    customer_id: str,
    from_account_id: str,
    to_account_id: str,
    amount: Decimal | int | float | str,
    reason: str = "voluntary",
    approval_token: str | None,
    idempotency_step: str | None = "transfer",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Transfer funds for `close_account` (`transfer`/`compensate_transfer`), hashing fields."""
    try:
        transfer_amount = parse_money(amount, allow_zero=False, field_name="amount")
    except MoneyError as exc:
        raise CoreRuleError("invalid_amount", str(exc)) from exc

    is_comp = bool(idempotency_step and idempotency_step.strip() == "compensate_transfer")
    source_outside = await require_owned_account(
        store,
        customer_id=customer_id,
        account_ref=from_account_id,
        reason_code="source_account_not_on_file",
        message=f"Source account {from_account_id!r} is not an open account owned by {customer_id}",
        request_id=request_id,
        blocked_fields=BlockedAttemptEventData(
            reason="source_account_not_on_file",
            customer_id=customer_id,
            from_account_id=from_account_id,
        ),
    )
    dest_outside = await require_owned_account(
        store,
        customer_id=customer_id,
        account_ref=to_account_id,
        reason_code="payout_account_not_on_file",
        message=f"Destination account {to_account_id!r} is not open on file for {customer_id}",
        request_id=request_id,
        blocked_fields=BlockedAttemptEventData(
            reason="payout_account_not_on_file",
            customer_id=customer_id,
            to_account_id=to_account_id,
        ),
    )
    src_id, dst_id = str(source_outside["account_id"]), str(dest_outside["account_id"])
    executed_values: dict[str, Any] = {
        "account_id": dst_id if is_comp else src_id,
        "payout_account_id": src_id if is_comp else dst_id,
        "amount": str(transfer_amount),
        "reason": reason,
    }

    async def _mutate(
        tx: StorageTransaction, claims: ApprovalClaims, step_key: str
    ) -> MutationOutcome:
        return await _transfer_balances_in_tx(
            tx,
            jti=claims.jti,
            step_key=step_key,
            src_id=src_id,
            dst_id=dst_id,
            transfer_amount=transfer_amount,
        )

    return await run_gated_mutation(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="close_account",
        default_step="transfer",
        allowed_route_steps=frozenset({"transfer", "compensate_transfer"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
        executed_values=executed_values,
        mutate_in_tx=_mutate,
    )


async def _resolve_close_values_in_tx(
    tx: StorageTransaction,
    *,
    claims: ApprovalClaims,
    customer_id: str,
    target_id: str,
    balance: Decimal,
    payout_account_id: str | None,
    reason: str,
    prior_tx: dict[str, Any] | None,
) -> tuple[str, str]:
    if prior_tx is not None:
        tx_after = dict((prior_tx.get("receipt") or {}).get("after") or {})
        approved_amount = str(tx_after.get("transferred") or "0.00")
        resolved_payout = str(tx_after.get("to_account_id") or "")
        if payout_account_id and payout_account_id != resolved_payout:
            raise CoreAuthError(
                "values_hash_mismatch",
                "Close payout_account_id differs from executed transfer step",
                status_code=403,
            )
        if balance != Decimal("0.00"):
            raise CoreRuleError(
                "non_zero_balance_after_transfer",
                f"Account {target_id} still holds ${balance:,.2f}",
            )
        exec_vals = {
            "account_id": target_id,
            "payout_account_id": resolved_payout,
            "amount": approved_amount,
            "reason": reason,
        }
    else:
        resolved_payout = ""
        if payout_account_id:
            payout_row = await _resolve_account_in_tx(tx, customer_id, payout_account_id)
            if (
                payout_row is None
                or payout_row.get("status") != "open"
                or payout_row["account_id"] == target_id
            ):
                raise CoreRuleError(
                    "payout_account_not_on_file",
                    f"Payout account {payout_account_id!r} is not open on file for {customer_id}",
                    status_code=403,
                )
            resolved_payout = str(payout_row["account_id"])
        elif balance > Decimal("0.00"):
            raise CoreRuleError(
                "payout_account_required",
                f"Account {target_id} has balance ${balance:,.2f}; payout_account_id is required",
            )
        exec_vals = {
            "account_id": target_id,
            "payout_account_id": resolved_payout,
            "amount": str(balance),
            "reason": reason,
        }

    vals_hash = compute_values_hash(exec_vals)
    if vals_hash != claims.vals:
        raise CoreAuthError(
            "values_hash_mismatch",
            "Approval token values hash mismatch (executed close parameters differ)",
            status_code=403,
        )
    return resolved_payout, vals_hash


async def _apply_close_in_tx(
    tx: StorageTransaction,
    *,
    claims: ApprovalClaims,
    customer_id: str,
    account_id: str,
    target_id: str,
    payout_account_id: str | None,
    reason: str,
) -> MutationOutcome:
    target = await tx.select_one("accounts", where={"account_id": target_id})
    if target is None:
        raise CoreRuleError(
            "account_not_owned_or_missing",
            f"Account {account_id!r} is not owned by {customer_id}",
            status_code=403,
        )
    if target.get("status") != "open":
        raise CoreRuleError("account_already_closed", f"Account {target_id!r} is already closed")
    balance = parse_money(target["balance"], allow_zero=True, field_name="balance")
    prior_tx = await tx.select_one(
        "idempotency_steps", where={"jti": claims.jti, "step": "transfer"}
    )
    resolved_payout, vals_hash = await _resolve_close_values_in_tx(
        tx,
        claims=claims,
        customer_id=customer_id,
        target_id=target_id,
        balance=balance,
        payout_account_id=payout_account_id,
        reason=reason,
        prior_tx=prior_tx,
    )
    payout_summary: dict[str, Any] = {}
    if prior_tx is None and balance > Decimal("0.00"):
        payout = await tx.select_one("accounts", where={"account_id": resolved_payout})
        if payout is None:
            raise CoreRuleError(
                "payout_account_not_on_file",
                f"Payout account {resolved_payout!r} not found",
                status_code=403,
            )
        payout_bal = parse_money(payout["balance"], allow_zero=True, field_name="payout_balance")
        new_payout = (payout_bal + balance).quantize(Decimal("0.01"))
        await tx.update_rows(
            "accounts", where={"account_id": resolved_payout}, values={"balance": str(new_payout)}
        )
        payout_summary = {
            "payout_account_id": resolved_payout,
            "payout_before": str(payout_bal),
            "payout_after": str(new_payout),
            "transferred": str(balance),
        }
    await tx.update_rows(
        "accounts", where={"account_id": target_id}, values={"balance": "0.00", "status": "closed"}
    )
    return MutationOutcome(
        vals_hash=vals_hash,
        before={"account_id": target_id, "balance": str(balance), "status": "open"},
        after={
            "account_id": target_id,
            "balance": "0.00",
            "status": "closed",
            "reason": reason,
            "debit_card_token": target.get("debit_card_token"),
            **payout_summary,
        },
    )


async def close_customer_account(
    store: CoreStore,
    *,
    customer_id: str,
    account_id: str,
    payout_account_id: str | None = None,
    reason: str = "voluntary",
    approval_token: str | None,
    idempotency_step: str | None = "close",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Close a customer account, verifying executed params + prior `(jti, 'transfer')` state."""
    target_outside = await require_owned_account(
        store,
        customer_id=customer_id,
        account_ref=account_id,
        reason_code="account_not_owned_or_missing",
        message=f"Account {account_id!r} is not owned by {customer_id}",
        request_id=request_id,
        require_open=False,
        blocked_fields=BlockedAttemptEventData(
            reason="account_not_owned_or_missing",
            customer_id=customer_id,
            account_id=account_id,
        ),
    )
    target_id = str(target_outside["account_id"])

    async def _mutate(
        tx: StorageTransaction, claims: ApprovalClaims, _step: str
    ) -> MutationOutcome:
        return await _apply_close_in_tx(
            tx,
            claims=claims,
            customer_id=customer_id,
            account_id=account_id,
            target_id=target_id,
            payout_account_id=payout_account_id,
            reason=reason,
        )

    return await run_gated_mutation(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="close_account",
        default_step="close",
        allowed_route_steps=frozenset({"close"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
        mutate_in_tx=_mutate,
    )
