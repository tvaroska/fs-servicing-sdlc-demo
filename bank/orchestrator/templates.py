"""Deterministic customer-facing message templates (Build Plan §4.3)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bank.common.money import format_money


def format_customer_handle(raw: Any, *, acc_type: str | None = None) -> str:
    """Format an internal account or card identifier into a plain customer handle."""
    val = str(raw or "").strip()
    if not val:
        return ""
    if val.startswith("tok_cc_"):
        return f"credit card ending {val.removeprefix('tok_cc_')}"
    if val.startswith("tok_deb_"):
        return f"debit card ending {val.removeprefix('tok_deb_')}"
    if val.startswith("ACC-"):
        digits = val.removeprefix("ACC-")
        last4 = digits[-4:] if len(digits) >= 4 else digits
        resolved_type = (acc_type or "").strip().lower()
        if not resolved_type or resolved_type == "account":
            resolved_type = "checking" if last4.endswith("01") else "savings"
        return f"{resolved_type} ending {last4}"
    return val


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
        hold = dict(after.get("active_mail_hold") or after)
        start = hold.get("start_date", "")
        end = hold.get("end_date", "")
        raw_days = hold.get("days", "")
        days = (
            int(float(raw_days))
            if isinstance(raw_days, (int, float))
            or (isinstance(raw_days, str) and raw_days.replace(".", "", 1).isdigit())
            else raw_days
        )
        return f"Mail hold active from {start} through {end} ({days} days, Receipt {receipt_id})."

    if action == "close_account":
        acc_id = after.get("account_id", "")
        acc_label = format_customer_handle(acc_id)
        tx_rec = dict(receipt.get("transfer_receipt") or {})
        tx_after = dict(tx_rec.get("after") or {})
        payout_id = after.get("payout_account_id") or tx_after.get("to_account_id") or ""
        payout_label = format_customer_handle(payout_id)
        amount = (
            tx_after.get("transferred")
            or tx_after.get("amount")
            or after.get("transferred_amount")
            or "0.00"
        )
        card_rec = dict(receipt.get("card_cancel_receipt") or {})
        card_id = (card_rec.get("after") or {}).get("card_id")
        parts = [f"Closed {acc_label}"]
        if payout_label and str(amount) not in {"0", "0.00"}:
            parts.append(f"{format_money(str(amount))} transferred to {payout_label}")
        if card_id:
            parts.append(f"{format_customer_handle(card_id)} cancelled")
        parts.append(f"Receipt {receipt_id}")
        return f"{parts[0]} ({'; '.join(parts[1:])})."

    if action == "open_account":
        opened = dict(after.get("opened_account") or after)
        acc_id = opened.get("account_id", "")
        acc_type = opened.get("type", "savings")
        bal = opened.get("balance", "0.00")
        acc_label = format_customer_handle(acc_id, acc_type=str(acc_type))
        return (
            f"Opened {acc_label} with opening balance "
            f"{format_money(str(bal))} (Receipt {receipt_id})."
        )

    if action in {"freeze_card", "replace_card"}:
        card_id = after.get("card_id") or after.get("card_token") or ""
        card_label = format_customer_handle(card_id)
        cap_label = card_label[:1].upper() + card_label[1:] if card_label else "Card"
        status = after.get("status", action)
        return f"{cap_label} updated to {status} (Receipt {receipt_id})."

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
    """Format the customer-facing message when policy returns `stopped == True`."""
    if handoff_tag == "sanctions_review":
        return (
            "We couldn't complete this request online. A banking specialist will review "
            "your application and follow up with you."
        )
    reason_suffix = f" ({'; '.join(reasons)})" if reasons else ""
    if handoff_tag == "fraud_case":
        return (
            "To protect your account, we cannot complete this closure automatically and have "
            f"opened a fraud review case with our operations team{reason_suffix}."
        )
    if handoff_tag == "vendor_unavailable":
        return (
            "Card services are temporarily unavailable. We have routed your "
            f"request to an operations specialist who will complete it for you{reason_suffix}."
        )
    return f"Your request has been routed to a specialist for review{reason_suffix}."
