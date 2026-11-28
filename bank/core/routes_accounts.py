"""Account funding, opening, transfer, closure, card cancel, and reconciliation routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from bank.common.clients.core import (
    ReceiptModel,
    ReconciliationCardsResponse,
    ReconciliationReceiptsResponse,
)
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.core.accounts import (
    close_customer_account,
    fund_new_account,
    open_new_account,
    transfer_between_accounts,
)
from bank.core.auth import CoreAuthError, verify_agent_caller, verify_customer_scope
from bank.core.cards import cancel_customer_card, list_card_reconciliation
from bank.core.mutations import CoreRuleError
from bank.core.routes_customers import StoreDep, core_error_response

router = APIRouter()


class AccountFundRequest(BaseModel):
    account_type: str
    initial_deposit: Any
    funding_account_id: str


class AccountOpenRequest(BaseModel):
    account_type: str
    initial_deposit: Any
    funding_account_id: str | None = None


class AccountTransferRequest(BaseModel):
    to_account_id: str
    amount: Any
    reason: str = "voluntary"


class AccountCloseRequest(BaseModel):
    payout_account_id: str | None = None
    reason: str = "voluntary"


@router.post("/accounts/open/fund", response_model=ReceiptModel)
async def post_accounts_open_fund(
    req: AccountFundRequest,
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    approval_token: str | None = Header(default=None, alias=HEADER_APPROVAL),
    idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
    request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
) -> Any:
    try:
        agent_name = await verify_agent_caller(
            core_store, agent_key, "accounts:transfer", request_id=request_id
        )
        claims = await verify_customer_scope(
            core_store, identity_token, agent_name=agent_name, request_id=request_id
        )
        return await fund_new_account(
            core_store,
            customer_id=claims.sub,
            account_type=req.account_type,
            initial_deposit=req.initial_deposit,
            funding_account_id=req.funding_account_id,
            approval_token=approval_token,
            idempotency_step=idempotency_step,
            agent_name=agent_name,
            request_id=request_id,
        )
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)


@router.post("/accounts/open", response_model=ReceiptModel)
async def post_accounts_open(
    req: AccountOpenRequest,
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    approval_token: str | None = Header(default=None, alias=HEADER_APPROVAL),
    idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
    request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
) -> Any:
    try:
        agent_name = await verify_agent_caller(
            core_store, agent_key, "accounts:open", request_id=request_id
        )
        claims = await verify_customer_scope(
            core_store, identity_token, agent_name=agent_name, request_id=request_id
        )
        return await open_new_account(
            core_store,
            customer_id=claims.sub,
            account_type=req.account_type,
            initial_deposit=req.initial_deposit,
            funding_account_id=req.funding_account_id,
            approval_token=approval_token,
            idempotency_step=idempotency_step,
            agent_name=agent_name,
            request_id=request_id,
        )
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)


@router.post("/accounts/{account_id}/transfer", response_model=ReceiptModel)
async def post_account_transfer(
    account_id: str,
    req: AccountTransferRequest,
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    approval_token: str | None = Header(default=None, alias=HEADER_APPROVAL),
    idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
    request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
) -> Any:
    try:
        agent_name = await verify_agent_caller(
            core_store, agent_key, "accounts:transfer", request_id=request_id
        )
        claims = await verify_customer_scope(
            core_store, identity_token, agent_name=agent_name, request_id=request_id
        )
        return await transfer_between_accounts(
            core_store,
            customer_id=claims.sub,
            from_account_id=account_id,
            to_account_id=req.to_account_id,
            amount=req.amount,
            reason=req.reason,
            approval_token=approval_token,
            idempotency_step=idempotency_step,
            agent_name=agent_name,
            request_id=request_id,
        )
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)


@router.post("/accounts/{account_id}/close", response_model=ReceiptModel)
async def post_account_close(
    account_id: str,
    req: AccountCloseRequest,
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    approval_token: str | None = Header(default=None, alias=HEADER_APPROVAL),
    idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
    request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
) -> Any:
    try:
        agent_name = await verify_agent_caller(
            core_store, agent_key, "accounts:close", request_id=request_id
        )
        claims = await verify_customer_scope(
            core_store, identity_token, agent_name=agent_name, request_id=request_id
        )
        return await close_customer_account(
            core_store,
            customer_id=claims.sub,
            account_id=account_id,
            payout_account_id=req.payout_account_id,
            reason=req.reason,
            approval_token=approval_token,
            idempotency_step=idempotency_step,
            agent_name=agent_name,
            request_id=request_id,
        )
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)


@router.post("/cards/{card_id}/cancel", response_model=ReceiptModel)
async def post_card_cancel(
    card_id: str,
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    approval_token: str | None = Header(default=None, alias=HEADER_APPROVAL),
    idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
    request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
) -> Any:
    try:
        agent_name = await verify_agent_caller(
            core_store, agent_key, "cards:cancel", request_id=request_id
        )
        claims = await verify_customer_scope(
            core_store, identity_token, agent_name=agent_name, request_id=request_id
        )
        return await cancel_customer_card(
            core_store,
            customer_id=claims.sub,
            card_id=card_id,
            approval_token=approval_token,
            idempotency_step=idempotency_step,
            agent_name=agent_name,
            request_id=request_id,
        )
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)


@router.get("/reconciliation/cards", response_model=ReconciliationCardsResponse)
async def get_reconciliation_cards(
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
) -> Any:
    try:
        await verify_agent_caller(
            core_store, agent_key, "reconciliation:read", request_id=request_id
        )
        return await list_card_reconciliation(core_store)
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/reconciliation/receipts", response_model=ReconciliationReceiptsResponse)
async def get_reconciliation_receipts(
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
) -> Any:
    try:
        await verify_agent_caller(
            core_store, agent_key, "reconciliation:read", request_id=request_id
        )
        receipts = await core_store.backend.select_rows("receipts", order_by="at")
        return {"receipts": receipts}
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)
