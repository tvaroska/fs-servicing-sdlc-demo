"""Shared deterministic customer-facing OTP retry and lockout messages."""

from __future__ import annotations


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
