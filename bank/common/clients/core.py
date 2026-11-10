"""Typed HTTP client for simulated Core Banking (`:8020`, `ADR-012`)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from bank.common.clients.base import BaseServiceClient
from bank.common.servicing import ReceiptModel as ReceiptModel


class CustomerHandlesResponse(BaseModel):
    customer_id: str
    account_handles: list[str] = Field(default_factory=list)
    accounts_by_handle: dict[str, dict[str, Any]] = Field(default_factory=dict)
    card_handles: list[str] = Field(default_factory=list)
    cards_by_handle: dict[str, dict[str, Any]] = Field(default_factory=dict)


class CustomerFactsResponse(BaseModel):
    customer_id: str
    full_name: str
    email: str
    phone: str
    address_changed_days: int
    addresses: list[dict[str, Any]] = Field(default_factory=list)
    accounts: list[dict[str, Any]] = Field(default_factory=list)
    balances: dict[str, str] = Field(default_factory=dict)
    cards: list[dict[str, Any]] = Field(default_factory=list)
    handles: CustomerHandlesResponse


class ReconciliationCardsResponse(BaseModel):
    cards: list[dict[str, Any]] = Field(default_factory=list)


class ReconciliationReceiptsResponse(BaseModel):
    receipts: list[ReceiptModel] = Field(default_factory=list)


class CoreClient(BaseServiceClient):
    """Pooled typed client for `bank.core` (`:8020`)."""

    service_name = "core"
    default_url = "http://localhost:8020"
    env_var = "FS_CORE_URL"
    key_kind = "agent"
    require_caller = True

    async def get_customer_handles(
        self,
        customer_id: str,
        *,
        identity_token: str | None = None,
        request_id: str = "req_core",
        agent_name: str | None = None,
    ) -> CustomerHandlesResponse:
        return await self.request_model(
            "GET",
            f"/customers/{customer_id}/handles",
            CustomerHandlesResponse,
            headers=self._service_headers(
                agent_name,
                identity_token=identity_token,
                request_id=request_id,
            ),
        )

    async def get_customer_facts(
        self,
        customer_id: str,
        *,
        identity_token: str | None = None,
        request_id: str = "req_core",
        agent_name: str | None = None,
    ) -> CustomerFactsResponse:
        return await self.request_model(
            "GET",
            f"/customers/{customer_id}/facts",
            CustomerFactsResponse,
            headers=self._service_headers(
                agent_name,
                identity_token=identity_token,
                request_id=request_id,
            ),
        )

    async def update_customer_address(
        self,
        customer_id: str,
        *,
        street: str,
        city: str,
        state: str,
        zip_code: str,
        replace_mailing: bool = False,
        identity_token: str,
        approval_token: str,
        idempotency_step: str = "address_change",
        request_id: str = "req_addr",
        agent_name: str | None = None,
    ) -> ReceiptModel:
        return await self.request_model(
            "POST",
            f"/customers/{customer_id}/address",
            ReceiptModel,
            headers=self._service_headers(
                agent_name or "address_change",
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                request_id=request_id,
            ),
            json_body={
                "street": street,
                "city": city,
                "state": state,
                "zip_code": zip_code,
                "replace_mailing": replace_mailing,
            },
        )

    async def create_mail_hold(
        self,
        customer_id: str,
        *,
        start_date: str,
        end_date: str,
        identity_token: str,
        request_id: str = "req_hold",
        agent_name: str | None = None,
    ) -> ReceiptModel:
        return await self.request_model(
            "POST",
            f"/customers/{customer_id}/mail-hold",
            ReceiptModel,
            headers=self._service_headers(
                agent_name or "mail_hold",
                identity_token=identity_token,
                request_id=request_id,
            ),
            json_body={
                "start_date": start_date,
                "end_date": end_date,
            },
        )

    async def fund_account_open(
        self,
        *,
        account_type: str,
        initial_deposit: str,
        funding_account_id: str,
        identity_token: str,
        approval_token: str,
        idempotency_step: str = "fund",
        request_id: str = "req_open",
        agent_name: str | None = None,
    ) -> ReceiptModel:
        return await self.request_model(
            "POST",
            "/accounts/open/fund",
            ReceiptModel,
            headers=self._service_headers(
                agent_name or "open_account",
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                request_id=request_id,
            ),
            json_body={
                "account_type": account_type,
                "initial_deposit": initial_deposit,
                "funding_account_id": funding_account_id,
            },
        )

    async def open_account(
        self,
        *,
        account_type: str,
        initial_deposit: str,
        funding_account_id: str | None,
        identity_token: str,
        approval_token: str,
        idempotency_step: str = "open",
        request_id: str = "req_open",
        agent_name: str | None = None,
    ) -> ReceiptModel:
        return await self.request_model(
            "POST",
            "/accounts/open",
            ReceiptModel,
            headers=self._service_headers(
                agent_name or "open_account",
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                request_id=request_id,
            ),
            json_body={
                "account_type": account_type,
                "initial_deposit": initial_deposit,
                "funding_account_id": funding_account_id,
            },
        )

    async def transfer_between_accounts(
        self,
        from_account_id: str,
        *,
        to_account_id: str,
        amount: str,
        reason: str = "voluntary",
        identity_token: str,
        approval_token: str,
        idempotency_step: str = "transfer",
        request_id: str = "req_transfer",
        agent_name: str | None = None,
    ) -> ReceiptModel:
        return await self.request_model(
            "POST",
            f"/accounts/{from_account_id}/transfer",
            ReceiptModel,
            headers=self._service_headers(
                agent_name or "close_account",
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                request_id=request_id,
            ),
            json_body={
                "to_account_id": to_account_id,
                "amount": amount,
                "reason": reason,
            },
        )

    async def close_account(
        self,
        account_id: str,
        *,
        payout_account_id: str | None,
        reason: str,
        identity_token: str,
        approval_token: str,
        idempotency_step: str = "close",
        request_id: str = "req_close",
        agent_name: str | None = None,
    ) -> ReceiptModel:
        return await self.request_model(
            "POST",
            f"/accounts/{account_id}/close",
            ReceiptModel,
            headers=self._service_headers(
                agent_name or "close_account",
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                request_id=request_id,
            ),
            json_body={
                "payout_account_id": payout_account_id,
                "reason": reason,
            },
        )

    async def cancel_card(
        self,
        card_id: str,
        *,
        identity_token: str,
        approval_token: str,
        idempotency_step: str = "cancel_card",
        request_id: str = "req_cancel",
        agent_name: str | None = None,
    ) -> ReceiptModel:
        return await self.request_model(
            "POST",
            f"/cards/{card_id}/cancel",
            ReceiptModel,
            headers=self._service_headers(
                agent_name or "close_account",
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                request_id=request_id,
            ),
            json_body={},
        )

    async def get_reconciliation_receipts(
        self,
        *,
        agent_name: str | None = None,
        request_id: str = "req_audit",
    ) -> list[dict[str, Any]]:
        res = await self.request_model(
            "GET",
            "/reconciliation/receipts",
            ReconciliationReceiptsResponse,
            headers=self._service_headers(
                agent_name or "auditor",
                request_id=request_id,
            ),
        )
        return [r.model_dump(mode="json") for r in res.receipts]

    async def get_reconciliation_cards(
        self,
        *,
        agent_name: str | None = None,
        request_id: str = "req_audit",
    ) -> list[dict[str, Any]]:
        res = await self.request_model(
            "GET",
            "/reconciliation/cards",
            ReconciliationCardsResponse,
            headers=self._service_headers(
                agent_name or "auditor",
                request_id=request_id,
            ),
        )
        return res.cards
