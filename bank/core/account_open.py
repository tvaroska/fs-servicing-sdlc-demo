"""Account funding and opening domain mutations (`open_account`) for Core Banking."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from bank.common.approval import ApprovalClaims
from bank.common.events import BlockedAttemptEventData
from bank.common.money import MoneyError, parse_money
from bank.common.store import StorageTransaction
from bank.core.auth import CoreAuthError
from bank.core.mutations import (
    MIN_OPENING_DEPOSIT,
    CoreRuleError,
    MutationOutcome,
    ensure_sufficient_funds,
    require_owned_account,
    run_gated_mutation,
)
from bank.core.store import CoreStore


def _validate_open_deposit(
    account_type: str, initial_deposit: Decimal | int | float | str
) -> Decimal:
    if account_type not in {"checking", "savings"}:
        raise CoreRuleError("invalid_account_type", f"Unsupported account_type: {account_type!r}")
    try:
        deposit = parse_money(initial_deposit, allow_zero=False, field_name="initial_deposit")
    except MoneyError as exc:
        raise CoreRuleError("invalid_deposit", str(exc)) from exc
    if deposit < MIN_OPENING_DEPOSIT:
        raise CoreRuleError(
            "below_minimum_deposit",
            f"Minimum opening deposit is ${MIN_OPENING_DEPOSIT:,.2f}",
        )
    return deposit


async def _debit_open_source_in_tx(
    tx: StorageTransaction, *, account_id: str, deposit: Decimal
) -> tuple[Decimal, Decimal]:
    source = await tx.select_one("accounts", where={"account_id": account_id})
    if source is None or source.get("status") != "open":
        raise CoreRuleError(
            "funding_account_not_on_file",
            f"Funding account {account_id!r} is not open",
            status_code=403,
        )
    source_bal = parse_money(source["balance"], allow_zero=True, field_name="source_balance")
    new_bal = ensure_sufficient_funds(
        available=source_bal, requested=deposit, label="Initial deposit"
    )
    await tx.update_rows(
        "accounts", where={"account_id": account_id}, values={"balance": str(new_bal)}
    )
    return source_bal, new_bal


async def fund_new_account(
    store: CoreStore,
    *,
    customer_id: str,
    account_type: str,
    initial_deposit: Decimal | int | float | str,
    funding_account_id: str,
    approval_token: str | None,
    idempotency_step: str | None = "fund",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Step 1 (`fund`) of `open_account`: debit the owned funding account atomically."""
    deposit = _validate_open_deposit(account_type, initial_deposit)
    source_outside = await require_owned_account(
        store,
        customer_id=customer_id,
        account_ref=funding_account_id,
        reason_code="funding_account_not_on_file",
        message=(
            f"Funding account {funding_account_id!r} is not an open account owned by {customer_id}"
        ),
        request_id=request_id,
        blocked_fields=BlockedAttemptEventData(
            reason="funding_account_not_on_file",
            customer_id=customer_id,
            funding_account_id=funding_account_id,
        ),
    )
    resolved_id = str(source_outside["account_id"])
    executed_values: dict[str, Any] = {
        "account_type": account_type,
        "initial_deposit": str(deposit),
        "funding_account_id": resolved_id,
    }

    async def _mutate(
        tx: StorageTransaction, claims: ApprovalClaims, _step: str
    ) -> MutationOutcome:
        if await tx.select_one("idempotency_steps", where={"jti": claims.jti, "step": "open"}):
            raise CoreAuthError(
                "fund_after_open_refused",
                "Cannot execute 'fund' step after 'open' step has already completed",
                status_code=409,
            )
        source_bal, new_bal = await _debit_open_source_in_tx(
            tx, account_id=resolved_id, deposit=deposit
        )
        return MutationOutcome(
            receipt_action="transfer",
            before={
                "from_account_id": resolved_id,
                "from_balance": str(source_bal),
                "to_account_id": "NEW_ACCOUNT",
                "to_balance": "0.00",
            },
            after={
                "from_account_id": resolved_id,
                "from_balance": str(new_bal),
                "to_account_id": "NEW_ACCOUNT",
                "to_balance": str(deposit),
                "transferred": str(deposit),
            },
        )

    return await run_gated_mutation(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="open_account",
        default_step="fund",
        allowed_route_steps=frozenset({"fund"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
        executed_values=executed_values,
        mutate_in_tx=_mutate,
    )


async def _apply_open_funding_in_tx(
    tx: StorageTransaction,
    *,
    jti: str,
    vals_hash: str,
    resolved_funding_id: str | None,
    deposit: Decimal,
) -> tuple[dict[str, Any], dict[str, Any]]:
    prior_fund = await tx.select_one("idempotency_steps", where={"jti": jti, "step": "fund"})
    if prior_fund is not None:
        if prior_fund.get("values_hash") != vals_hash:
            raise CoreAuthError(
                "idempotency_values_mismatch",
                "Prior fund step values_hash does not match open_account values",
                status_code=409,
            )
        pf_rcpt = dict(prior_fund.get("receipt") or {})
        pf_before = dict(pf_rcpt.get("before") or {})
        pf_after = dict(pf_rcpt.get("after") or {})
        prior_src = str(pf_after.get("from_account_id") or "")
        if not prior_src or (resolved_funding_id and prior_src != resolved_funding_id):
            raise CoreRuleError(
                "funding_account_required",
                "Prior fund receipt does not match the requested funding account",
                status_code=400,
            )
        return (
            {
                "funding_account_id": pf_before.get("from_account_id"),
                "funding_balance": pf_before.get("from_balance"),
            },
            {
                "funding_account_id": pf_after.get("from_account_id"),
                "funding_balance": pf_after.get("from_balance"),
            },
        )
    if not resolved_funding_id:
        raise CoreRuleError(
            "funding_account_required",
            "Opening an account requires a verified funding account debit",
            status_code=400,
        )
    source_bal, new_bal = await _debit_open_source_in_tx(
        tx, account_id=resolved_funding_id, deposit=deposit
    )
    return (
        {"funding_account_id": resolved_funding_id, "funding_balance": str(source_bal)},
        {"funding_account_id": resolved_funding_id, "funding_balance": str(new_bal)},
    )


async def open_new_account(
    store: CoreStore,
    *,
    customer_id: str,
    account_type: str,
    initial_deposit: Decimal | int | float | str,
    funding_account_id: str | None = None,
    approval_token: str | None,
    idempotency_step: str | None = "open",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Open a checking or savings account, requiring an owned funding debit or prior `fund` step."""
    deposit = _validate_open_deposit(account_type, initial_deposit)
    clean_funding = str(funding_account_id or "").strip()
    if not clean_funding:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(
                reason="funding_account_required",
                customer_id=customer_id,
                action="open_account",
            ),
        )
        raise CoreRuleError(
            "funding_account_required",
            "Opening an account requires an owned funding_account_id",
            status_code=400,
        )
    source_outside = await require_owned_account(
        store,
        customer_id=customer_id,
        account_ref=clean_funding,
        reason_code="funding_account_not_on_file",
        message=(
            f"Funding account {clean_funding!r} is not an open account owned by {customer_id}"
        ),
        request_id=request_id,
        blocked_fields=BlockedAttemptEventData(
            reason="funding_account_not_on_file",
            customer_id=customer_id,
            funding_account_id=clean_funding,
        ),
    )
    resolved_funding_id = str(source_outside["account_id"])

    executed_values: dict[str, Any] = {
        "account_type": account_type,
        "initial_deposit": str(deposit),
        "funding_account_id": resolved_funding_id,
    }

    async def _mutate(
        tx: StorageTransaction, claims: ApprovalClaims, _step: str
    ) -> MutationOutcome:
        funding_before, funding_after = await _apply_open_funding_in_tx(
            tx,
            jti=claims.jti,
            vals_hash=claims.vals,
            resolved_funding_id=resolved_funding_id,
            deposit=deposit,
        )
        existing = await tx.select_rows(
            "accounts", where={"customer_id": customer_id}, order_by="account_id"
        )
        prefix = customer_id.replace("CUST", "").lstrip("0") or "1"
        created_acc = await tx.insert_row(
            "accounts",
            {
                "account_id": f"ACC-{int(prefix) * 1000 + len(existing) + 1}",
                "customer_id": customer_id,
                "type": account_type,
                "balance": str(deposit),
                "status": "open",
                "debit_card_token": None,
            },
        )
        return MutationOutcome(
            before={"account_count": len(existing), **funding_before},
            after={"opened_account": created_acc, **funding_after},
        )

    return await run_gated_mutation(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="open_account",
        default_step="open",
        allowed_route_steps=frozenset({"open"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
        executed_values=executed_values,
        mutate_in_tx=_mutate,
    )
