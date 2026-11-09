"""Core Banking business rules, atomic mutations, receipts, and notices (Pass E1)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from bank.common.ids import new_receipt_id
from bank.common.money import MoneyError, parse_money
from bank.common.servicing import ReceiptModel
from bank.common.store import StorageTransaction
from bank.core.auth import (
    CoreAuthError,
    check_idempotency_in_tx,
    record_idempotency_in_tx,
    verify_approval_envelope,
    verify_executed_values_hash,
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


def _build_receipt(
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


async def _resolve_account_in_tx(
    tx: StorageTransaction,
    customer_id: str,
    account_ref: str,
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
    approval_token: str | None,
    idempotency_step: str | None = None,
    agent_name: str,
    request_id: str = "req_core",
) -> dict[str, Any]:
    """Update a customer's primary (and optionally mailing) address with executed-param hashing."""
    executed_values: dict[str, Any] = {
        "street": street,
        "city": city,
        "state": state,
        "zip_code": zip_code,
        "replace_mailing": bool(replace_mailing),
    }
    claims, step_key, explicit = await verify_approval_envelope(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="address_change",
        default_step="address_change",
        allowed_route_steps=frozenset({"address_change"}),
        idempotency_step=idempotency_step,
        expected_values=executed_values,
        request_id=request_id,
    )
    vals_hash = claims.vals

    notice_to_send: dict[str, Any] | None = None
    replayed_err: CoreAuthError | None = None
    receipt: dict[str, Any] = {}
    was_cached = False

    try:
        async with store.backend.transaction() as tx:
            cached = await check_idempotency_in_tx(
                tx, jti=claims.jti, step_key=step_key, explicit=explicit, vals_hash=vals_hash
            )
            if cached is not None:
                receipt = cached
                was_cached = True
            else:
                cust = await tx.select_one("customers", where={"customer_id": customer_id})
                if cust is None:
                    raise CoreRuleError(
                        "customer_not_found",
                        f"Customer {customer_id!r} not found",
                        status_code=404,
                    )
                before_addrs = await tx.select_rows(
                    "addresses", where={"customer_id": customer_id}
                )
                old_primary = next((a for a in before_addrs if a.get("type") == "primary"), None)

                await tx.update_rows(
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
                    await tx.update_rows(
                        "addresses",
                        where={"customer_id": customer_id, "type": "mailing"},
                        values={
                            "street": street,
                            "city": city,
                            "state": state,
                            "zip_code": zip_code,
                        },
                    )
                await tx.update_rows(
                    "customers",
                    where={"customer_id": customer_id},
                    values={"last_address_change_days": 0},
                )
                after_addrs = await tx.select_rows(
                    "addresses", where={"customer_id": customer_id}
                )
                if old_primary is not None:
                    old_dest = (
                        f"{old_primary['street']}, {old_primary['city']}, "
                        f"{old_primary['state']} {old_primary['zip_code']}"
                    )
                    notice_to_send = {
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
                receipt = _build_receipt(
                    action="address_change",
                    customer_id=customer_id,
                    before={"addresses": before_addrs},
                    after={"addresses": after_addrs, "address_changed_days": 0},
                    approval_jti=claims.jti,
                )
                await tx.insert_row("receipts", receipt)
                await record_idempotency_in_tx(
                    tx,
                    jti=claims.jti,
                    step_key=step_key,
                    explicit=explicit,
                    vals_hash=vals_hash,
                    receipt=receipt,
                )
    except CoreAuthError as exc:
        replayed_err = exc

    if replayed_err is not None:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data={
                "reason": replayed_err.code,
                "jti": claims.jti,
                "action": "address_change",
            },
        )
        raise replayed_err

    if not was_cached:
        if notice_to_send is not None:
            await store.send_notice(notice_to_send)
        await store.record_event(
            request_id=request_id,
            event_type="receipt",
            data=receipt,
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
        receipt = _build_receipt(
            action="mail_hold",
            customer_id=customer_id,
            before={"active_mail_hold": None},
            after={"active_mail_hold": hold_row},
            approval_jti=None,
        )
        await tx.insert_row("receipts", receipt)

    await store.record_event(
        request_id=request_id,
        event_type="receipt",
        data=receipt,
    )
    return receipt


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

    claims, step_key, explicit = await verify_approval_envelope(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="open_account",
        default_step="fund",
        allowed_route_steps=frozenset({"fund"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
    )

    source_outside = await resolve_customer_account(store, customer_id, funding_account_id)
    if source_outside is None or source_outside.get("status") != "open":
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data={
                "reason": "funding_account_not_on_file",
                "customer_id": customer_id,
                "funding_account_id": funding_account_id,
            },
        )
        raise CoreRuleError(
            "funding_account_not_on_file",
            f"Funding account {funding_account_id!r} is not an open account owned by {customer_id}",
            status_code=403,
        )

    executed_values: dict[str, Any] = {
        "account_type": account_type,
        "initial_deposit": str(deposit),
        "funding_account_id": str(source_outside["account_id"]),
    }
    vals_hash = await verify_executed_values_hash(
        store,
        claims=claims,
        executed_values=executed_values,
        customer_id=customer_id,
        action="open_account",
        request_id=request_id,
    )

    receipt: dict[str, Any] = {}
    was_cached = False
    replayed_err: CoreAuthError | None = None

    try:
        async with store.backend.transaction() as tx:
            cached = await check_idempotency_in_tx(
                tx, jti=claims.jti, step_key=step_key, explicit=explicit, vals_hash=vals_hash
            )
            if cached is not None:
                receipt = cached
                was_cached = True
            else:
                prior_open = await tx.select_one(
                    "idempotency_steps",
                    where={"jti": claims.jti, "step": "open"},
                )
                if prior_open is not None:
                    raise CoreAuthError(
                        "fund_after_open_refused",
                        "Cannot execute 'fund' step after 'open' step has already completed",
                        status_code=409,
                    )
                source = await tx.select_one(
                    "accounts", where={"account_id": source_outside["account_id"]}
                )
                if source is None or source.get("status") != "open":
                    raise CoreRuleError(
                        "funding_account_not_on_file",
                        f"Funding account {funding_account_id!r} is not open",
                        status_code=403,
                    )
                source_bal = parse_money(
                    source["balance"], allow_zero=True, field_name="source_balance"
                )
                if deposit > source_bal:
                    suggested = (
                        str((deposit / Decimal("10")).quantize(Decimal("0.01")))
                        if (deposit / Decimal("10")) <= source_bal
                        else None
                    )
                    raise CoreRuleError(
                        "insufficient_funds",
                        (
                            f"Initial deposit ${deposit:,.2f} exceeds available "
                            f"balance ${source_bal:,.2f}"
                        ),
                        status_code=400,
                        details={
                            "available_balance": str(source_bal),
                            "requested_amount": str(deposit),
                            "suggested_amount": suggested,
                        },
                    )
                new_source_bal = (source_bal - deposit).quantize(Decimal("0.01"))
                await tx.update_rows(
                    "accounts",
                    where={"account_id": source["account_id"]},
                    values={"balance": str(new_source_bal)},
                )
                receipt = _build_receipt(
                    action="transfer",
                    customer_id=customer_id,
                    before={
                        "from_account_id": source["account_id"],
                        "from_balance": str(source_bal),
                        "to_account_id": "NEW_ACCOUNT",
                        "to_balance": "0.00",
                    },
                    after={
                        "from_account_id": source["account_id"],
                        "from_balance": str(new_source_bal),
                        "to_account_id": "NEW_ACCOUNT",
                        "to_balance": str(deposit),
                        "transferred": str(deposit),
                    },
                    approval_jti=claims.jti,
                )
                await tx.insert_row("receipts", receipt)
                await record_idempotency_in_tx(
                    tx,
                    jti=claims.jti,
                    step_key=step_key,
                    explicit=explicit,
                    vals_hash=vals_hash,
                    receipt=receipt,
                )
    except CoreAuthError as exc:
        replayed_err = exc

    if replayed_err is not None:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data={"reason": replayed_err.code, "jti": claims.jti, "action": "open_account"},
        )
        raise replayed_err

    if not was_cached:
        await store.record_event(
            request_id=request_id,
            event_type="receipt",
            data=receipt,
        )
    return receipt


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
    """Open a checking or savings account, reading prior `(jti, 'fund')` state from Core itself."""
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

    claims, step_key, explicit = await verify_approval_envelope(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="open_account",
        default_step="open",
        allowed_route_steps=frozenset({"open"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
    )

    resolved_funding_id: str | None = None
    if funding_account_id:
        source_outside = await resolve_customer_account(store, customer_id, funding_account_id)
        if source_outside is None or source_outside.get("status") != "open":
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                data={
                    "reason": "funding_account_not_on_file",
                    "customer_id": customer_id,
                    "funding_account_id": funding_account_id,
                },
            )
            raise CoreRuleError(
                "funding_account_not_on_file",
                (
                    f"Funding account {funding_account_id!r} is not an open account owned "
                    f"by {customer_id}"
                ),
                status_code=403,
            )
        resolved_funding_id = str(source_outside["account_id"])

    executed_values: dict[str, Any] = {
        "account_type": account_type,
        "initial_deposit": str(deposit),
        **({"funding_account_id": resolved_funding_id} if resolved_funding_id else {}),
    }
    vals_hash = await verify_executed_values_hash(
        store,
        claims=claims,
        executed_values=executed_values,
        customer_id=customer_id,
        action="open_account",
        request_id=request_id,
    )

    receipt: dict[str, Any] = {}
    was_cached = False
    replayed_err: CoreAuthError | None = None

    try:
        async with store.backend.transaction() as tx:
            cached = await check_idempotency_in_tx(
                tx, jti=claims.jti, step_key=step_key, explicit=explicit, vals_hash=vals_hash
            )
            if cached is not None:
                receipt = cached
                was_cached = True
            else:
                prior_fund = await tx.select_one(
                    "idempotency_steps",
                    where={"jti": claims.jti, "step": "fund"},
                )
                already_funded_in_core = False
                funding_before: dict[str, Any] = {}
                funding_after: dict[str, Any] = {}

                if prior_fund is not None:
                    if prior_fund.get("values_hash") != vals_hash:
                        raise CoreAuthError(
                            "idempotency_values_mismatch",
                            "Prior fund step values_hash does not match open_account values",
                            status_code=409,
                        )
                    already_funded_in_core = True
                    pf_rcpt = dict(prior_fund.get("receipt") or {})
                    pf_before = dict(pf_rcpt.get("before") or {})
                    pf_after = dict(pf_rcpt.get("after") or {})
                    funding_before = {
                        "funding_account_id": pf_before.get("from_account_id"),
                        "funding_balance": pf_before.get("from_balance"),
                    }
                    funding_after = {
                        "funding_account_id": pf_after.get("from_account_id"),
                        "funding_balance": pf_after.get("from_balance"),
                    }

                if resolved_funding_id and not already_funded_in_core:
                    source = await tx.select_one(
                        "accounts", where={"account_id": resolved_funding_id}
                    )
                    if source is None or source.get("status") != "open":
                        raise CoreRuleError(
                            "funding_account_not_on_file",
                            f"Funding account {resolved_funding_id!r} is not open",
                            status_code=403,
                        )
                    source_bal = parse_money(
                        source["balance"], allow_zero=True, field_name="source_balance"
                    )
                    if deposit > source_bal:
                        suggested = (
                            str((deposit / Decimal("10")).quantize(Decimal("0.01")))
                            if (deposit / Decimal("10")) <= source_bal
                            else None
                        )
                        raise CoreRuleError(
                            "insufficient_funds",
                            (
                                f"Initial deposit ${deposit:,.2f} exceeds available "
                                f"balance ${source_bal:,.2f}"
                            ),
                            status_code=400,
                            details={
                                "available_balance": str(source_bal),
                                "requested_amount": str(deposit),
                                "suggested_amount": suggested,
                            },
                        )
                    new_source_bal = (source_bal - deposit).quantize(Decimal("0.01"))
                    await tx.update_rows(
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

                existing_accounts = await tx.select_rows(
                    "accounts",
                    where={"customer_id": customer_id},
                    order_by="account_id",
                )
                prefix = customer_id.replace("CUST", "").lstrip("0") or "1"
                next_seq = len(existing_accounts) + 1
                new_account_id = f"ACC-{int(prefix) * 1000 + next_seq}"

                created_acc = await tx.insert_row(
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

                receipt = _build_receipt(
                    action="open_account",
                    customer_id=customer_id,
                    before={"account_count": len(existing_accounts), **funding_before},
                    after={"opened_account": created_acc, **funding_after},
                    approval_jti=claims.jti,
                )
                await tx.insert_row("receipts", receipt)
                await record_idempotency_in_tx(
                    tx,
                    jti=claims.jti,
                    step_key=step_key,
                    explicit=explicit,
                    vals_hash=vals_hash,
                    receipt=receipt,
                )
    except CoreAuthError as exc:
        replayed_err = exc

    if replayed_err is not None:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data={"reason": replayed_err.code, "jti": claims.jti, "action": "open_account"},
        )
        raise replayed_err

    if not was_cached:
        await store.record_event(
            request_id=request_id,
            event_type="receipt",
            data=receipt,
        )
    return receipt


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

    claims, step_key, explicit = await verify_approval_envelope(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="close_account",
        default_step="transfer",
        allowed_route_steps=frozenset({"transfer", "compensate_transfer"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
    )

    source_outside = await resolve_customer_account(store, customer_id, from_account_id)
    if source_outside is None or source_outside.get("status") != "open":
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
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

    dest_outside = await resolve_customer_account(store, customer_id, to_account_id)
    if dest_outside is None or dest_outside.get("status") != "open":
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data={
                "reason": "payout_account_not_on_file",
                "customer_id": customer_id,
                "to_account_id": to_account_id,
            },
        )
        raise CoreRuleError(
            "payout_account_not_on_file",
            f"Destination account {to_account_id!r} is not open on file for {customer_id}",
            status_code=403,
        )

    if step_key == "compensate_transfer":
        executed_values: dict[str, Any] = {
            "account_id": str(dest_outside["account_id"]),
            "payout_account_id": str(source_outside["account_id"]),
            "amount": str(transfer_amount),
            "reason": reason,
        }
    else:
        executed_values = {
            "account_id": str(source_outside["account_id"]),
            "payout_account_id": str(dest_outside["account_id"]),
            "amount": str(transfer_amount),
            "reason": reason,
        }

    vals_hash = await verify_executed_values_hash(
        store,
        claims=claims,
        executed_values=executed_values,
        customer_id=customer_id,
        action="close_account",
        request_id=request_id,
    )

    receipt: dict[str, Any] = {}
    was_cached = False
    replayed_err: CoreAuthError | None = None

    try:
        async with store.backend.transaction() as tx:
            cached = await check_idempotency_in_tx(
                tx, jti=claims.jti, step_key=step_key, explicit=explicit, vals_hash=vals_hash
            )
            if cached is not None:
                receipt = cached
                was_cached = True
            else:
                if step_key == "compensate_transfer":
                    prior_tx = await tx.select_one(
                        "idempotency_steps", where={"jti": claims.jti, "step": "transfer"}
                    )
                    prior_close = await tx.select_one(
                        "idempotency_steps", where={"jti": claims.jti, "step": "close"}
                    )
                    if prior_tx is None or prior_close is not None:
                        raise CoreRuleError(
                            "invalid_compensation_state",
                            "Compensation requires a completed transfer and an unclosed account",
                            status_code=409,
                        )

                source = await tx.select_one(
                    "accounts", where={"account_id": source_outside["account_id"]}
                )
                dest = await tx.select_one(
                    "accounts", where={"account_id": dest_outside["account_id"]}
                )
                if (
                    source is None
                    or dest is None
                    or source.get("status") != "open"
                    or dest.get("status") != "open"
                ):
                    raise CoreRuleError(
                        "account_not_open",
                        "Both source and destination accounts must be open",
                        status_code=400,
                    )

                source_bal = parse_money(
                    source["balance"], allow_zero=True, field_name="source_balance"
                )
                dest_bal = parse_money(
                    dest["balance"], allow_zero=True, field_name="dest_balance"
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

                await tx.update_rows(
                    "accounts",
                    where={"account_id": source["account_id"]},
                    values={"balance": str(new_source_bal)},
                )
                await tx.update_rows(
                    "accounts",
                    where={"account_id": dest["account_id"]},
                    values={"balance": str(new_dest_bal)},
                )
                receipt = _build_receipt(
                    action="transfer",
                    customer_id=customer_id,
                    before={
                        "from_account_id": source["account_id"],
                        "from_balance": str(source_bal),
                        "to_account_id": dest["account_id"],
                        "to_balance": str(dest_bal),
                    },
                    after={
                        "from_account_id": source["account_id"],
                        "from_balance": str(new_source_bal),
                        "to_account_id": dest["account_id"],
                        "to_balance": str(new_dest_bal),
                        "transferred": str(transfer_amount),
                    },
                    approval_jti=claims.jti,
                )
                await tx.insert_row("receipts", receipt)
                await record_idempotency_in_tx(
                    tx,
                    jti=claims.jti,
                    step_key=step_key,
                    explicit=explicit,
                    vals_hash=vals_hash,
                    receipt=receipt,
                )
    except CoreAuthError as exc:
        replayed_err = exc

    if replayed_err is not None:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data={"reason": replayed_err.code, "jti": claims.jti, "action": "close_account"},
        )
        raise replayed_err

    if not was_cached:
        await store.record_event(
            request_id=request_id,
            event_type="receipt",
            data=receipt,
        )
    return receipt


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
    claims, step_key, explicit = await verify_approval_envelope(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="close_account",
        default_step="close",
        allowed_route_steps=frozenset({"close"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
    )

    target_outside = await resolve_customer_account(store, customer_id, account_id)
    if target_outside is None:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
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

    receipt: dict[str, Any] = {}
    was_cached = False
    blocked_err: CoreAuthError | CoreRuleError | None = None

    try:
        async with store.backend.transaction() as tx:
            prior_close = await tx.select_one(
                "idempotency_steps", where={"jti": claims.jti, "step": step_key}
            )
            if prior_close is not None:
                if prior_close.get("values_hash") != claims.vals:
                    raise CoreAuthError(
                        "idempotency_values_mismatch",
                        "Idempotency key reused with different values hash",
                        status_code=409,
                    )
                if not explicit:
                    raise CoreAuthError(
                        "replayed_approval_token",
                        f"Approval token {claims.jti!r} has already been consumed",
                        status_code=409,
                    )
                receipt = dict(prior_close["receipt"])
                was_cached = True
            else:
                target = await tx.select_one(
                    "accounts", where={"account_id": target_outside["account_id"]}
                )
                if target is None:
                    raise CoreRuleError(
                        "account_not_owned_or_missing",
                        f"Account {account_id!r} is not owned by {customer_id}",
                        status_code=403,
                    )
                if target.get("status") != "open":
                    raise CoreRuleError(
                        "account_already_closed",
                        f"Account {target['account_id']!r} is already closed",
                    )

                balance = parse_money(target["balance"], allow_zero=True, field_name="balance")
                prior_tx = await tx.select_one(
                    "idempotency_steps", where={"jti": claims.jti, "step": "transfer"}
                )

                payout_summary: dict[str, Any] = {}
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
                            f"Account {target['account_id']} still holds ${balance:,.2f}",
                        )
                    executed_values = {
                        "account_id": str(target["account_id"]),
                        "payout_account_id": resolved_payout,
                        "amount": approved_amount,
                        "reason": reason,
                    }
                else:
                    resolved_payout = ""
                    if payout_account_id:
                        payout_row = await _resolve_account_in_tx(
                            tx, customer_id, payout_account_id
                        )
                        if (
                            payout_row is None
                            or payout_row.get("status") != "open"
                            or payout_row["account_id"] == target["account_id"]
                        ):
                            raise CoreRuleError(
                                "payout_account_not_on_file",
                                (
                                    f"Payout account {payout_account_id!r} is not an open "
                                    f"account on file for {customer_id}"
                                ),
                                status_code=403,
                            )
                        resolved_payout = str(payout_row["account_id"])
                    elif balance > Decimal("0.00"):
                        raise CoreRuleError(
                            "payout_account_required",
                            (
                                f"Account {target['account_id']} has balance ${balance:,.2f}; "
                                "payout_account_id on file is required"
                            ),
                        )

                    executed_values = {
                        "account_id": str(target["account_id"]),
                        "payout_account_id": resolved_payout,
                        "amount": str(balance),
                        "reason": reason,
                    }

                from bank.common.approval import compute_values_hash

                vals_hash = compute_values_hash(executed_values)
                if vals_hash != claims.vals:
                    raise CoreAuthError(
                        "values_hash_mismatch",
                        "Approval token values hash mismatch (executed close parameters differ)",
                        status_code=403,
                    )

                if prior_tx is None and balance > Decimal("0.00"):
                    payout = await tx.select_one(
                        "accounts", where={"account_id": resolved_payout}
                    )
                    if payout is None:
                        raise CoreRuleError(
                            "payout_account_not_on_file",
                            f"Payout account {resolved_payout!r} not found",
                            status_code=403,
                        )
                    payout_bal = parse_money(
                        payout["balance"], allow_zero=True, field_name="payout_balance"
                    )
                    new_payout_bal = (payout_bal + balance).quantize(Decimal("0.01"))
                    await tx.update_rows(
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

                await tx.update_rows(
                    "accounts",
                    where={"account_id": target["account_id"]},
                    values={"balance": "0.00", "status": "closed"},
                )

                receipt = _build_receipt(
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
                )
                await tx.insert_row("receipts", receipt)
                await record_idempotency_in_tx(
                    tx,
                    jti=claims.jti,
                    step_key=step_key,
                    explicit=explicit,
                    vals_hash=vals_hash,
                    receipt=receipt,
                )
    except (CoreAuthError, CoreRuleError) as exc:
        blocked_err = exc

    if blocked_err is not None:
        if isinstance(blocked_err, CoreAuthError) or blocked_err.status_code == 403:
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                data={
                    "reason": blocked_err.code,
                    "customer_id": customer_id,
                    "action": "close_account",
                    "jti": claims.jti,
                },
            )
        raise blocked_err

    if not was_cached:
        await store.record_event(
            request_id=request_id,
            event_type="receipt",
            data=receipt,
        )
    return receipt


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
    claims, step_key, explicit = await verify_approval_envelope(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="close_account",
        default_step="cancel_card",
        allowed_route_steps=frozenset({"cancel_card"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
    )

    receipt: dict[str, Any] = {}
    was_cached = False
    blocked_err: CoreAuthError | CoreRuleError | None = None

    try:
        async with store.backend.transaction() as tx:
            cached = await check_idempotency_in_tx(
                tx, jti=claims.jti, step_key=step_key, explicit=explicit, vals_hash=claims.vals
            )
            if cached is not None:
                receipt = cached
                was_cached = True
            else:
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
                    ((prior_close.get("receipt") or {}).get("before") or {}).get("account_id")
                    or ""
                )
                if str(card.get("linked_account_id") or "") != closed_acct_id:
                    raise CoreAuthError(
                        "values_hash_mismatch",
                        f"Card {card_id!r} is not linked to closed account {closed_acct_id!r}",
                        status_code=403,
                    )

                before_status = str(card.get("status") or "active")
                await tx.update_rows(
                    "cards",
                    where={"card_id": card_id},
                    values={"status": "cancelled"},
                )
                receipt = _build_receipt(
                    action="cancel_card",
                    customer_id=customer_id,
                    before={"card_id": card_id, "status": before_status},
                    after={"card_id": card_id, "status": "cancelled"},
                    approval_jti=claims.jti,
                )
                await tx.insert_row("receipts", receipt)
                await record_idempotency_in_tx(
                    tx,
                    jti=claims.jti,
                    step_key=step_key,
                    explicit=explicit,
                    vals_hash=claims.vals,
                    receipt=receipt,
                )
    except (CoreAuthError, CoreRuleError) as exc:
        blocked_err = exc

    if blocked_err is not None:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data={
                "reason": blocked_err.code,
                "customer_id": customer_id,
                "card_id": card_id,
                "jti": claims.jti,
            },
        )
        raise blocked_err

    if not was_cached:
        await store.record_event(
            request_id=request_id,
            event_type="receipt",
            data=receipt,
        )
    return receipt


async def list_card_reconciliation(store: CoreStore) -> dict[str, Any]:
    """Return all cards and their statuses for auditor checks (`GET /reconciliation/cards`)."""
    cards = await store.backend.select_rows("cards", order_by="card_id")
    return {"cards": cards}
