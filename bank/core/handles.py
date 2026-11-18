"""Account and card handle generation and resolution (`Build Plan §2.8, §3.3`)."""

from __future__ import annotations

from typing import Any

from bank.core.store import CoreStore


def format_account_handle(account_type: str, account_id: str) -> str:
    """Build a customer-facing handle such as `'checking ending 1001'`."""
    digits = account_id.split("-")[-1]
    return f"{account_type} ending {digits}"


def format_card_handle(card_type: str, last4: str) -> str:
    """Build a customer-facing card handle such as `'credit card ending 4821'`."""
    return f"{card_type} card ending {last4}"


async def get_customer_handles(
    store: CoreStore,
    customer_id: str,
) -> dict[str, Any]:
    """Return all open account handles and active/frozen card handles owned by `customer_id`."""
    accounts = await store.backend.select_rows(
        "accounts",
        where={"customer_id": customer_id},
        order_by="account_id",
    )
    cards = await store.backend.select_rows(
        "cards",
        where={"customer_id": customer_id},
        order_by="card_id",
    )

    account_handles: dict[str, dict[str, Any]] = {}
    for acc in accounts:
        if acc.get("status") != "open":
            continue
        last4 = str(acc["account_id"]).split("-")[-1]
        handle = format_account_handle(str(acc["type"]), str(acc["account_id"]))
        account_handles[handle] = {
            "handle": handle,
            "account_id": acc["account_id"],
            "type": acc["type"],
            "last4": last4,
            "status": str(acc["status"]),
            "balance": acc["balance"],
            "debit_card_token": acc.get("debit_card_token"),
        }

    card_handles: dict[str, dict[str, Any]] = {}
    for card in cards:
        if card.get("status") == "cancelled":
            continue
        handle = format_card_handle(str(card["type"]), str(card["last4"]))
        card_handles[handle] = {
            "handle": handle,
            "card_id": card["card_id"],
            "type": card["type"],
            "last4": card["last4"],
            "linked_account_id": card.get("linked_account_id"),
            "status": card["status"],
        }

    return {
        "customer_id": customer_id,
        "account_handles": list(account_handles.keys()),
        "accounts_by_handle": account_handles,
        "card_handles": list(card_handles.keys()),
        "cards_by_handle": card_handles,
    }


async def resolve_customer_account(
    store: CoreStore,
    customer_id: str,
    identifier: str,
) -> dict[str, Any] | None:
    """Resolve an `account_id` (`ACC-1001`) or handle (`checking ending 1001`) for `customer_id`."""
    direct = await store.backend.select_one("accounts", where={"account_id": identifier})
    if direct is not None and direct.get("customer_id") == customer_id:
        return direct

    normalized = identifier.strip().lower()
    accounts = await store.backend.select_rows("accounts", where={"customer_id": customer_id})
    for acc in accounts:
        handle = format_account_handle(str(acc["type"]), str(acc["account_id"])).lower()
        digits = str(acc["account_id"]).split("-")[-1].lower()
        if normalized in {handle, digits}:
            return acc
    type_matches = [
        acc
        for acc in accounts
        if acc.get("status") == "open" and str(acc["type"]).lower() == normalized
    ]
    if len(type_matches) == 1:
        return type_matches[0]
    return None


async def resolve_customer_card(
    store: CoreStore,
    customer_id: str,
    identifier: str,
) -> dict[str, Any] | None:
    """Resolve a `card_id` (`tok_cc_4821`) or card handle for `customer_id`."""
    direct = await store.backend.select_one("cards", where={"card_id": identifier})
    if direct is not None and direct.get("customer_id") == customer_id:
        return direct

    normalized = identifier.strip().lower()
    cards = await store.backend.select_rows("cards", where={"customer_id": customer_id})
    for card in cards:
        handle = format_card_handle(str(card["type"]), str(card["last4"])).lower()
        last4 = str(card["last4"]).lower()
        short_handle = f"card ending {last4}"
        if normalized in {handle, short_handle, last4, str(card["type"]).lower()}:
            return card
    return None
