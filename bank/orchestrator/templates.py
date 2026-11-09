"""Deterministic customer-facing message templates (Build Plan §4.3)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bank.common.money import format_money


def format_receipt_confirmation(receipt: Mapping[str, Any]) -> str:
    """Format a deterministic confirmation string from a Core Banking `receipt` dict."""
    action = str(receipt.get("action") or "")
    receipt_id = str(receipt.get("receipt_id") or "")
    after = dict(receipt.get("after") or {})

    if action == "address_change":
        addrs = list(after.get("addresses") or [])
        primary = next((a for a in addrs if a.get("type") == "primary"), addrs[0] if addrs else {})
        addr_str = (
            f"{primary.get('street', '')}, {primary.get('city', '')}, "
            f"{primary.get('state', '')} {primary.get('zip_code', '')}"
        ).strip(", ")
        return (
            f"Address updated to {addr_str} (Receipt {receipt_id}). "
            "A confirmation notice was mailed to your previous address."
        )

    if action == "mail_hold":
        hold = dict(after.get("active_mail_hold") or {})
        start = hold.get("start_date", "")
        end = hold.get("end_date", "")
        days = hold.get("days", "")
        return (
            f"Mail hold active from {start} through {end} "
            f"({days} days, Receipt {receipt_id})."
        )

    if action == "close_account":
        acc_id = after.get("account_id", "")
        tx_rec = dict(receipt.get("transfer_receipt") or {})
        tx_after = dict(tx_rec.get("after") or {})
        payout_id = after.get("payout_account_id") or tx_after.get("to_account_id") or ""
        amount = (
            tx_after.get("transferred")
            or tx_after.get("amount")
            or after.get("transferred_amount")
            or "0.00"
        )
        card_rec = dict(receipt.get("card_cancel_receipt") or {})
        card_id = (card_rec.get("after") or {}).get("card_id")
        parts = [f"Closed account {acc_id}"]
        if payout_id and str(amount) not in {"0", "0.00"}:
            parts.append(f"{format_money(str(amount))} transferred to {payout_id}")
        if card_id:
            parts.append(f"debit card {card_id} cancelled")
        parts.append(f"Receipt {receipt_id}")
        return f"{parts[0]} ({'; '.join(parts[1:])})."

    if action == "open_account":
        acc_id = after.get("account_id", "")
        acc_type = after.get("type", "account")
        bal = after.get("balance", "0.00")
        return (
            f"Opened {acc_type} account {acc_id} with opening balance "
            f"{format_money(str(bal))} (Receipt {receipt_id})."
        )

    if action in {"freeze_card", "replace_card"}:
        card_id = after.get("card_id") or after.get("card_token") or ""
        status = after.get("status", action)
        return f"Card {card_id} updated to {status} (Receipt {receipt_id})."

    return f"Completed {action} (Receipt {receipt_id})."


def format_otp_retry(remaining_attempts: int) -> str:
    """Format the OTP mismatch message (`Build Plan §3.2`)."""
    word = "try" if remaining_attempts == 1 else "tries"
    return f"That code didn't match. {remaining_attempts} {word} left."


def format_otp_lockout() -> str:
    """Format the 3-strike OTP lockout message."""
    return (
        "Too many incorrect verification codes. This approval has been locked and "
        "routed to an operations specialist."
    )


def format_insufficient_funds_prompt(
    *,
    available_balance: str,
    account_handle: str,
    suggested_amount: str | None = None,
) -> str:
    """Format the insufficient-funds message with optional 10x typo suggestion (§5.4)."""
    avail_str = format_money(available_balance)
    if suggested_amount:
        sugg_str = format_money(suggested_amount)
        return f"You have {avail_str} in {account_handle}. Did you mean {sugg_str}?"
    return f"You have {avail_str} in {account_handle}, which is less than the requested amount."


def format_policy_stop(handoff_tag: str, reasons: list[str] | None = None) -> str:
    """Format the customer-facing message when policy returns `outcome == 'stop'`."""
    reason_suffix = f" ({'; '.join(reasons)})" if reasons else ""
    if handoff_tag == "fraud_case":
        return (
            "To protect your account, we cannot complete this closure automatically and have "
            f"opened a fraud review case with our operations team{reason_suffix}."
        )
    if handoff_tag == "sanctions_review":
        return (
            "Your request requires a compliance review before we can proceed and has been "
            f"routed to our compliance team{reason_suffix}."
        )
    if handoff_tag == "vendor_unavailable":
        return (
            "The card servicing vendor is temporarily unavailable. We have routed your "
            f"request to an operations specialist who will complete it for you{reason_suffix}."
        )
    return f"Your request has been routed to a specialist for review{reason_suffix}."
