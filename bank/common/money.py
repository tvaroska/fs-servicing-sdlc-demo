"""Decimal money parsing, validation, and formatting (`P7`, Build Plan §2.8)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any


class MoneyError(ValueError):
    """Raised when a monetary amount is non-finite, negative, boolean, or malformed."""


def parse_money(
    value: Any,
    *,
    allow_zero: bool = False,
    field_name: str = "amount",
) -> Decimal:
    """Validate and quantize a monetary amount to 2 decimal places (`Decimal('0.01')`).

    Refuses `None`, `bool`, `float`, non-numeric strings, `NaN`, `Infinity`,
    `-Infinity`, >2 fractional digits, and negative numbers (plus `0.00` unless
    `allow_zero=True`).
    """
    if value is None or isinstance(value, bool):
        msg = f"{field_name} must be a finite numeric amount, got {value!r}"
        raise MoneyError(msg)
    if isinstance(value, float):
        msg = f"{field_name} must not be a binary float (use Decimal, int, or str), got {value!r}"
        raise MoneyError(msg)
    if not isinstance(value, (Decimal, int, str)):
        msg = f"{field_name} has unsupported type {type(value).__name__}"
        raise MoneyError(msg)

    raw_text = str(value).strip()
    if raw_text.startswith("$"):
        raw_text = raw_text[1:].replace(",", "").strip()
    try:
        dec = value if isinstance(value, Decimal) else Decimal(raw_text)
    except InvalidOperation as exc:
        msg = f"{field_name} is not a valid decimal number: {value!r}"
        raise MoneyError(msg) from exc

    if not dec.is_finite():
        msg = f"{field_name} must be finite (NaN and Infinity are refused)"
        raise MoneyError(msg)

    quantized = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if dec != quantized:
        msg = f"{field_name} cannot have more than 2 decimal places: {value!r}"
        raise MoneyError(msg)
    if allow_zero:
        if quantized < Decimal("0.00"):
            msg = f"{field_name} cannot be negative: {quantized}"
            raise MoneyError(msg)
    elif quantized <= Decimal("0.00"):
        msg = f"{field_name} must be positive (> 0.00): {quantized}"
        raise MoneyError(msg)

    return quantized


def format_money(value: Decimal | int | str) -> str:
    """Format a monetary amount as `$X,XXX.XX`."""
    dec = parse_money(value, allow_zero=True)
    return f"${dec:,.2f}"
