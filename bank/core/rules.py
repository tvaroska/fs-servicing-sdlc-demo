"""Core Banking business rules, mutations, receipts, and notices (Build Plan §3.3, §5)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from bank.common.ids import new_receipt_id
from bank.common.money import MoneyError, parse_money
from bank.common.servicing import ReceiptModel
from bank.core.auth import (
    record_idempotency_step,
    verify_and_check_idempotency,
)
from bank.core.handles import get_customer_handles, resolve_customer_account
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


async def _write_receipt(
    store: CoreStore,
    *,
    action: str,
    customer_id: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    approval_jti: str | None,
    request_id: str,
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
    receipt_dict = receipt.model_dump(mode="json")
    await store.backend.insert_row("receipts", receipt_dict)
    await store.record_event(
        request_id=request_id,
        event_type="receipt",
        actor_kind="service",
        actor_id="core",
        data=receipt_dict,
    )
    return receipt_dict


async def get_customer_facts(
    store: CoreStore,
    customer_id: str,
) -> dict[str, Any]:
    """Return customer profile, addresses, open accounts, cards, and `address_changed_days`."""
    cust = await store.backend.select_one("customers", where={"customer_id": customer_id})
    if cust is None:
        raise CoreRuleError(
            "customer_not_found", f"Customer {customer_id!r} not found", status_code=404
        )

    addresses = await store.backend.select_rows("addresses", where={"customer_id": customer_id})
    accounts = await store.backend.select_rows("accounts", where={"customer_id": customer_id})
    cards = await store.backend.select_rows("cards", where={"customer_id": customer_id})
    handles = await get_customer_handles(store, customer_id)

    balances = {
        str(acc["account_id"]): str(acc["balance"])
        for acc in accounts
        if acc.get("status") == "open"
    }
    return {
        "customer_id": customer_id,
        "full_name": cust["full_name"],
        "email": cust["email"],
        "phone": cust["phone"],
        "address_changed_days": int(cust.get("last_address_change_days") or 0),
        "addresses": addresses,
        "accounts": accounts,
        "balances": balances,
        "cards": cards,
        "handles": handles,
    }


async def update_customer_address(
    store: CoreStore,
    *,
    customer_id: str,
    street: str,
    city: str,
    state: str,
    zip_code: str,
    replace_mailing: bool = False,
    approved_values: Mapping[str, Any] | None = None,
    approval_token: str | None,
    idempotency_step: str | None = None,
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Update a customer's primary (and optionally mailing) address with approval verification."""
    values_to_check = (
        dict(approved_values)
        if approved_values is not None
        else {
            "street": street,
            "city": city,
            "state": state,
            "zip_code": zip_code,
        }
    )
    claims, existing_receipt = await verify_and_check_idempotency(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="address_change",
        expected_values=values_to_check,
        idempotency_step=idempotency_step,
        request_id=request_id,
    )
    if existing_receipt is not None:
        return existing_receipt

    cust = await store.backend.select_one("customers", where={"customer_id": customer_id})
    if cust is None:
        raise CoreRuleError(
            "customer_not_found", f"Customer {customer_id!r} not found", status_code=404
        )

    before_addrs = await store.backend.select_rows("addresses", where={"customer_id": customer_id})
    old_primary = next((a for a in before_addrs if a.get("type") == "primary"), None)

    await store.backend.update_rows(
        "addresses",
        where={"customer_id": customer_id, "type": "primary"},
        values={
            "street": street,
            "city": city,
            "state": state,
            "zip_code": zip_code,
        },
    )
    if replace_mailing:
        await store.backend.update_rows(
            "addresses",
            where={"customer_id": customer_id, "type": "mailing"},
            values={
                "street": street,
                "city": city,
                "state": state,
                "zip_code": zip_code,
            },
        )

    await store.backend.update_rows(
        "customers",
        where={"customer_id": customer_id},
        values={"last_address_change_days": 0},
    )

    after_addrs = await store.backend.select_rows("addresses", where={"customer_id": customer_id})
    if old_primary is not None:
        old_dest = (
            f"{old_primary['street']}, {old_primary['city']}, "
            f"{old_primary['state']} {old_primary['zip_code']}"
        )
        await store.send_notice(
            {
                "request_id": request_id,
                "customer_id": customer_id,
                "channel": "mail",
                "destination": old_dest,
                "subject": "Address Change Confirmation Notice",
                "body": (
                    "Your primary address on file was updated to "
                    f"{street}, {city}, {state} {zip_code}."
                ),
            }
        )

    receipt = await _write_receipt(
        store,
        action="address_change",
        customer_id=customer_id,
        before={"addresses": before_addrs},
        after={"addresses": after_addrs, "address_changed_days": 0},
        approval_jti=claims.jti,
        request_id=request_id,
    )
    await record_idempotency_step(
        store,
        jti=claims.jti,
        step=idempotency_step,
        values=values_to_check,
        receipt=receipt,
    )
    return receipt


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

    from bank.common.ids import _ulid_str

    hold_id = f"hold_{_ulid_str()}"
    hold_row = await store.backend.insert_row(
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
    return await _write_receipt(
        store,
        action="mail_hold",
        customer_id=customer_id,
        before={"active_mail_hold": None},
        after={"active_mail_hold": hold_row},
        approval_jti=None,
        request_id=request_id,
    )


async def transfer_between_accounts(
    store: CoreStore,
    *,
    customer_id: str,
    from_account_id: str,
    to_account_id: str,
    amount: Decimal | int | float | str,
    expected_action: str = "close_account",
    approved_values: Mapping[str, Any] | None = None,
    approval_token: str | None,
    idempotency_step: str | None = "transfer",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Transfer funds between two open accounts owned by the same `customer_id`."""
    try:
        transfer_amount = parse_money(amount, allow_zero=False, field_name="amount")
    except MoneyError as exc:
        raise CoreRuleError("invalid_amount", str(exc)) from exc

    values_to_check = (
        dict(approved_values)
        if approved_values is not None
        else {
            "from_account_id": from_account_id,
            "to_account_id": to_account_id,
            "amount": str(transfer_amount),
        }
    )
    claims, existing_receipt = await verify_and_check_idempotency(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action=expected_action,
        expected_values=values_to_check,
        idempotency_step=idempotency_step,
        request_id=request_id,
    )
    if existing_receipt is not None:
        return existing_receipt

    source = await resolve_customer_account(store, customer_id, from_account_id)
    if source is None or source.get("status") != "open":
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id=agent_name,
            data={
                "reason": "source_account_not_on_file",
                "customer_id": customer_id,
                "from_account_id": from_account_id,
            },
        )
        raise CoreRuleError(
            "source_account_not_on_file",
            f"Source account {from_account_id!r} is not an open account owned by {customer_id}",
            status_code=403,
        )

    is_new_account_funding = (
        expected_action == "open_account" and to_account_id == "NEW_ACCOUNT"
    )
    dest: dict[str, Any] | None = None
    if not is_new_account_funding:
        dest = await resolve_customer_account(store, customer_id, to_account_id)
        if dest is None or dest.get("status") != "open":
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                actor_kind="service",
                actor_id=agent_name,
                data={
                    "reason": "payout_account_not_on_file",
                    "customer_id": customer_id,
                    "to_account_id": to_account_id,
                },
            )
            raise CoreRuleError(
                "payout_account_not_on_file",
                (
                    f"Destination account {to_account_id!r} is not an open account on file "
                    f"for {customer_id}"
                ),
                status_code=403,
            )

    source_bal = parse_money(source["balance"], allow_zero=True, field_name="source_balance")
    dest_bal = (
        Decimal("0.00")
        if is_new_account_funding or dest is None
        else parse_money(dest["balance"], allow_zero=True, field_name="dest_balance")
    )
    if transfer_amount > source_bal:
        suggested = (
            str((transfer_amount / Decimal("10")).quantize(Decimal("0.01")))
            if (transfer_amount / Decimal("10")) <= source_bal
            else None
        )
        raise CoreRuleError(
            "insufficient_funds",
            (
                f"Requested transfer ${transfer_amount:,.2f} exceeds available "
                f"balance ${source_bal:,.2f}"
            ),
            status_code=400,
            details={
                "available_balance": str(source_bal),
                "requested_amount": str(transfer_amount),
                "suggested_amount": suggested,
            },
        )

    new_source_bal = (source_bal - transfer_amount).quantize(Decimal("0.01"))
    new_dest_bal = (dest_bal + transfer_amount).quantize(Decimal("0.01"))

    await store.backend.update_rows(
        "accounts",
        where={"account_id": source["account_id"]},
        values={"balance": str(new_source_bal)},
    )
    if dest is not None:
        await store.backend.update_rows(
            "accounts",
            where={"account_id": dest["account_id"]},
            values={"balance": str(new_dest_bal)},
        )

    dest_id = "NEW_ACCOUNT" if dest is None else str(dest["account_id"])
    receipt = await _write_receipt(
        store,
        action="transfer",
        customer_id=customer_id,
        before={
            "from_account_id": source["account_id"],
            "from_balance": str(source_bal),
            "to_account_id": dest_id,
            "to_balance": str(dest_bal),
        },
        after={
            "from_account_id": source["account_id"],
            "from_balance": str(new_source_bal),
            "to_account_id": dest_id,
            "to_balance": str(new_dest_bal),
            "transferred": str(transfer_amount),
        },
        approval_jti=claims.jti,
        request_id=request_id,
    )
    await record_idempotency_step(
        store,
        jti=claims.jti,
        step=idempotency_step,
        values=values_to_check,
        receipt=receipt,
    )
    return receipt


async def open_new_account(
    store: CoreStore,
    *,
    customer_id: str,
    account_type: str,
    initial_deposit: Decimal | int | float | str,
    funding_account_id: str | None = None,
    already_funded: bool = False,
    approved_values: Mapping[str, Any] | None = None,
    approval_token: str | None,
    idempotency_step: str | None = "open",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Open a checking or savings account (`>= $25.00` deposit, verified against balance)."""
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

    values_to_check = (
        dict(approved_values)
        if approved_values is not None
        else {
            "account_type": account_type,
            "initial_deposit": str(deposit),
            **({"funding_account_id": funding_account_id} if funding_account_id else {}),
        }
    )
    claims, existing_receipt = await verify_and_check_idempotency(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="open_account",
        expected_values=values_to_check,
        idempotency_step=idempotency_step,
        request_id=request_id,
    )
    if existing_receipt is not None:
        return existing_receipt

    funding_before: dict[str, Any] = {}
    funding_after: dict[str, Any] = {}
    if funding_account_id and not already_funded:
        source = await resolve_customer_account(store, customer_id, funding_account_id)
        if source is None or source.get("status") != "open":
            raise CoreRuleError(
                "funding_account_not_on_file",
                (
                    f"Funding account {funding_account_id!r} is not an open account owned "
                    f"by {customer_id}"
                ),
                status_code=403,
            )
        source_bal = parse_money(source["balance"], allow_zero=True, field_name="source_balance")
        if deposit > source_bal:
            suggested = (
                str((deposit / Decimal("10")).quantize(Decimal("0.01")))
                if (deposit / Decimal("10")) <= source_bal
                else None
            )
            raise CoreRuleError(
                "insufficient_funds",
                f"Initial deposit ${deposit:,.2f} exceeds available balance ${source_bal:,.2f}",
                status_code=400,
                details={
                    "available_balance": str(source_bal),
                    "requested_amount": str(deposit),
                    "suggested_amount": suggested,
                },
            )
        new_source_bal = (source_bal - deposit).quantize(Decimal("0.01"))
        await store.backend.update_rows(
            "accounts",
            where={"account_id": source["account_id"]},
            values={"balance": str(new_source_bal)},
        )
        funding_before = {
            "funding_account_id": source["account_id"],
            "funding_balance": str(source_bal),
        }
        funding_after = {
            "funding_account_id": source["account_id"],
            "funding_balance": str(new_source_bal),
        }

    existing_accounts = await store.backend.select_rows(
        "accounts",
        where={"customer_id": customer_id},
        order_by="account_id",
    )
    prefix = customer_id.replace("CUST", "").lstrip("0") or "1"
    next_seq = len(existing_accounts) + 1
    new_account_id = f"ACC-{int(prefix) * 1000 + next_seq}"

    created_acc = await store.backend.insert_row(
        "accounts",
        {
            "account_id": new_account_id,
            "customer_id": customer_id,
            "type": account_type,
            "balance": str(deposit),
            "status": "open",
            "debit_card_token": None,
        },
    )

    receipt = await _write_receipt(
        store,
        action="open_account",
        customer_id=customer_id,
        before={"account_count": len(existing_accounts), **funding_before},
        after={"opened_account": created_acc, **funding_after},
        approval_jti=claims.jti,
        request_id=request_id,
    )
    await record_idempotency_step(
        store,
        jti=claims.jti,
        step=idempotency_step,
        values=values_to_check,
        receipt=receipt,
    )
    return receipt


async def close_customer_account(
    store: CoreStore,
    *,
    customer_id: str,
    account_id: str,
    payout_account_id: str | None = None,
    reason: str = "voluntary",
    approved_values: Mapping[str, Any] | None = None,
    approval_token: str | None,
    idempotency_step: str | None = "close",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Close a customer account (moving any remaining balance to an on-file payout account)."""
    values_to_check = (
        dict(approved_values)
        if approved_values is not None
        else {
            "account_id": account_id,
            "reason": reason,
            **({"payout_account_id": payout_account_id} if payout_account_id else {}),
        }
    )
    claims, existing_receipt = await verify_and_check_idempotency(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="close_account",
        expected_values=values_to_check,
        idempotency_step=idempotency_step,
        request_id=request_id,
    )
    if existing_receipt is not None:
        return existing_receipt

    target = await resolve_customer_account(store, customer_id, account_id)
    if target is None:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id=agent_name,
            data={
                "reason": "account_not_owned_or_missing",
                "customer_id": customer_id,
                "account_id": account_id,
            },
        )
        raise CoreRuleError(
            "account_not_owned_or_missing",
            f"Account {account_id!r} is not owned by {customer_id}",
            status_code=403,
        )
    if target.get("status") != "open":
        raise CoreRuleError(
            "account_already_closed", f"Account {target['account_id']!r} is already closed"
        )

    balance = parse_money(target["balance"], allow_zero=True, field_name="balance")
    payout_summary: dict[str, Any] = {}
    if balance > Decimal("0.00"):
        if not payout_account_id:
            raise CoreRuleError(
                "payout_account_required",
                (
                    f"Account {target['account_id']} has balance ${balance:,.2f}; "
                    "payout_account_id on file is required"
                ),
            )
        payout = await resolve_customer_account(store, customer_id, payout_account_id)
        if (
            payout is None
            or payout.get("status") != "open"
            or payout["account_id"] == target["account_id"]
        ):
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                actor_kind="service",
                actor_id=agent_name,
                data={
                    "reason": "payout_account_not_on_file",
                    "customer_id": customer_id,
                    "payout_account_id": payout_account_id,
                },
            )
            raise CoreRuleError(
                "payout_account_not_on_file",
                (
                    f"Payout account {payout_account_id!r} is not an open account on file "
                    f"for {customer_id}"
                ),
                status_code=403,
            )
        payout_bal = parse_money(payout["balance"], allow_zero=True, field_name="payout_balance")
        new_payout_bal = (payout_bal + balance).quantize(Decimal("0.01"))
        await store.backend.update_rows(
            "accounts",
            where={"account_id": payout["account_id"]},
            values={"balance": str(new_payout_bal)},
        )
        payout_summary = {
            "payout_account_id": payout["account_id"],
            "payout_before": str(payout_bal),
            "payout_after": str(new_payout_bal),
            "transferred": str(balance),
        }

    await store.backend.update_rows(
        "accounts",
        where={"account_id": target["account_id"]},
        values={"balance": "0.00", "status": "closed"},
    )

    receipt = await _write_receipt(
        store,
        action="close_account",
        customer_id=customer_id,
        before={
            "account_id": target["account_id"],
            "balance": str(balance),
            "status": "open",
        },
        after={
            "account_id": target["account_id"],
            "balance": "0.00",
            "status": "closed",
            "reason": reason,
            "debit_card_token": target.get("debit_card_token"),
            **payout_summary,
        },
        approval_jti=claims.jti,
        request_id=request_id,
    )
    await record_idempotency_step(
        store,
        jti=claims.jti,
        step=idempotency_step,
        values=values_to_check,
        receipt=receipt,
    )
    return receipt


async def cancel_customer_card(
    store: CoreStore,
    *,
    customer_id: str,
    card_id: str,
    expected_action: str = "close_account",
    approved_values: Mapping[str, Any] | None = None,
    approval_token: str | None,
    idempotency_step: str | None = "cancel_card",
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Cancel a customer's debit card (e.g. `tok_deb_1001` when closing checking `ACC-1001`)."""
    values_to_check = dict(approved_values) if approved_values is not None else {"card_id": card_id}
    claims, existing_receipt = await verify_and_check_idempotency(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action=expected_action,
        expected_values=values_to_check,
        idempotency_step=idempotency_step,
        request_id=request_id,
    )
    if existing_receipt is not None:
        return existing_receipt

    card = await store.backend.select_one("cards", where={"card_id": card_id})
    if card is None or card.get("customer_id") != customer_id:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id=agent_name,
            data={
                "reason": "card_not_owned_or_missing",
                "customer_id": customer_id,
                "card_id": card_id,
            },
        )
        raise CoreRuleError(
            "card_not_owned_or_missing",
            f"Card {card_id!r} is not owned by {customer_id}",
            status_code=403,
        )

    before_status = str(card.get("status") or "active")
    await store.backend.update_rows(
        "cards",
        where={"card_id": card_id},
        values={"status": "cancelled"},
    )

    receipt = await _write_receipt(
        store,
        action="cancel_card",
        customer_id=customer_id,
        before={"card_id": card_id, "status": before_status},
        after={"card_id": card_id, "status": "cancelled"},
        approval_jti=claims.jti,
        request_id=request_id,
    )
    await record_idempotency_step(
        store,
        jti=claims.jti,
        step=idempotency_step,
        values=values_to_check,
        receipt=receipt,
    )
    return receipt


async def list_card_reconciliation(store: CoreStore) -> dict[str, Any]:
    """Return all cards and their statuses for auditor checks (`GET /reconciliation/cards`)."""
    cards = await store.backend.select_rows("cards", order_by="card_id")
    return {"cards": cards}
