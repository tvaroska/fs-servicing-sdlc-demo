"""Customer profile facts and primary/mailing address mutations for Core Banking."""

from __future__ import annotations

from typing import Any

from bank.common.approval import ApprovalClaims
from bank.common.store import StorageTransaction
from bank.core.handles import get_customer_handles
from bank.core.mutations import CoreRuleError, MutationOutcome, run_gated_mutation
from bank.core.store import CoreStore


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
    addr_fields = {"street": street, "city": city, "state": state, "zip_code": zip_code}

    async def _mutate(
        tx: StorageTransaction, _claims: ApprovalClaims, _step: str
    ) -> MutationOutcome:
        cust = await tx.select_one("customers", where={"customer_id": customer_id})
        if cust is None:
            raise CoreRuleError(
                "customer_not_found", f"Customer {customer_id!r} not found", status_code=404
            )
        before_addrs = await tx.select_rows("addresses", where={"customer_id": customer_id})
        old_primary = next((a for a in before_addrs if a.get("type") == "primary"), None)

        await tx.update_rows(
            "addresses", where={"customer_id": customer_id, "type": "primary"}, values=addr_fields
        )
        if replace_mailing:
            await tx.update_rows(
                "addresses",
                where={"customer_id": customer_id, "type": "mailing"},
                values=addr_fields,
            )
        await tx.update_rows(
            "customers",
            where={"customer_id": customer_id},
            values={"last_address_change_days": 0},
        )
        after_addrs = await tx.select_rows("addresses", where={"customer_id": customer_id})
        notice: dict[str, Any] | None = None
        if old_primary is not None:
            old_dest = (
                f"{old_primary['street']}, {old_primary['city']}, "
                f"{old_primary['state']} {old_primary['zip_code']}"
            )
            notice = {
                "request_id": request_id,
                "customer_id": customer_id,
                "channel": "mail",
                "destination": old_dest,
                "subject": "Address Change Confirmation Notice",
                "body": (
                    "Your primary address on file was updated to "
                    f"{street}, {city}, {state} {zip_code}. "
                    "Didn't request this change? Call Springfield Savings immediately at 555-0199."
                ),
            }
        return MutationOutcome(
            before={"addresses": before_addrs},
            after={"addresses": after_addrs, "address_changed_days": 0},
            notice=notice,
        )

    return await run_gated_mutation(
        store,
        approval_token=approval_token,
        agent_name=agent_name,
        customer_id=customer_id,
        expected_action="address_change",
        default_step="address_change",
        allowed_route_steps=frozenset({"address_change"}),
        idempotency_step=idempotency_step,
        request_id=request_id,
        envelope_values=executed_values,
        mutate_in_tx=_mutate,
    )
