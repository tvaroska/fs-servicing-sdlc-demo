"""Account aggregate re-exports (`account_open`, `account_close`) for Core Banking."""

from __future__ import annotations

from bank.core.account_close import close_customer_account, transfer_between_accounts
from bank.core.account_open import fund_new_account, open_new_account

__all__ = [
    "close_customer_account",
    "fund_new_account",
    "open_new_account",
    "transfer_between_accounts",
]
