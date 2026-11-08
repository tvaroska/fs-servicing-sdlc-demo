"""Seed simulated Core Banking tables from `config/customers.yaml` (Build Plan §3.3, §6)."""

from __future__ import annotations

from pathlib import Path

import yaml

from bank.common.keys import REPO_ROOT
from bank.common.money import parse_money
from bank.core.store import CoreStore

DEFAULT_CUSTOMERS_YAML = REPO_ROOT / "config" / "customers.yaml"


async def seed_core_from_yaml(
    store: CoreStore,
    customers_path: Path | None = None,
) -> None:
    """Populate `customers`, `addresses`, `accounts`, and `cards` if `customers` is empty."""
    existing_count = await store.backend.count_rows("customers")
    if existing_count > 0:
        return

    path = customers_path or DEFAULT_CUSTOMERS_YAML
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for cust in raw.get("customers") or []:
        cid = str(cust["customer_id"])
        await store.backend.insert_row(
            "customers",
            {
                "customer_id": cid,
                "username": str(cust["username"]),
                "full_name": str(cust["full_name"]),
                "email": str(cust["email"]),
                "phone": str(cust["phone"]),
                "last_address_change_days": int(cust.get("last_address_change_days", 180)),
            },
        )
        for addr in cust.get("addresses") or []:
            await store.backend.insert_row(
                "addresses",
                {
                    "customer_id": cid,
                    "type": str(addr["type"]),
                    "street": str(addr["street"]),
                    "city": str(addr["city"]),
                    "state": str(addr["state"]),
                    "zip_code": str(addr.get("zip") or addr.get("zip_code") or ""),
                },
            )
        for acc in cust.get("accounts") or []:
            bal = parse_money(acc["balance"], allow_zero=True, field_name="balance")
            await store.backend.insert_row(
                "accounts",
                {
                    "account_id": str(acc["account_id"]),
                    "customer_id": cid,
                    "type": str(acc["type"]),
                    "balance": str(bal),
                    "status": str(acc.get("status") or "open"),
                    "debit_card_token": acc.get("debit_card_token"),
                },
            )
        for card in cust.get("cards") or []:
            await store.backend.insert_row(
                "cards",
                {
                    "card_id": str(card["card_id"]),
                    "customer_id": cid,
                    "type": str(card["type"]),
                    "last4": str(card["last4"]),
                    "linked_account_id": card.get("linked_account_id"),
                    "vendor": card.get("vendor"),
                    "status": str(card.get("status") or "active"),
                },
            )
