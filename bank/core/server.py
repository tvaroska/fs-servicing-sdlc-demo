"""FastAPI server for simulated Core Banking (`:8020`, Build Plan §3.3, Pass E1)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.store import SqlBackend
from bank.core.auth import CoreAuthError, verify_agent_caller, verify_customer_scope
from bank.core.handles import get_customer_handles
from bank.core.rules import (
    CoreRuleError,
    cancel_customer_card,
    close_customer_account,
    create_mail_hold,
    fund_new_account,
    get_customer_facts,
    list_card_reconciliation,
    open_new_account,
    transfer_between_accounts,
    update_customer_address,
)
from bank.core.store import CORE_METADATA, CoreStore


class AddressUpdateRequest(BaseModel):
    street: str
    city: str
    state: str
    zip_code: str
    replace_mailing: bool = False


class MailHoldCreateRequest(BaseModel):
    start_date: str
    end_date: str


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


class CardCancelRequest(BaseModel):
    account_id: str | None = None
    payout_account_id: str | None = None
    amount: str | None = None
    reason: str = "voluntary"


def _error_response(exc: CoreAuthError | CoreRuleError) -> JSONResponse:
    if isinstance(exc, CoreAuthError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"status": "refused", "code": exc.code, "message": exc.message},
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "status": "refused",
            "code": exc.code,
            "message": exc.message,
            **exc.details,
        },
    )


def create_core_app(
    store: CoreStore | None = None,
    *,
    database_url: str | None = None,
) -> FastAPI:
    """Create the simulated Core Banking FastAPI application (`:8020`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_CORE_DB_URL")
        backend = SqlBackend(CORE_METADATA, db_url) if db_url else None
        core_store = CoreStore(
            backend=backend,
            records_url=os.getenv("FS_RECORDS_URL", "http://localhost:8010"),
            control_plane_url=os.getenv("FS_CONTROL_PLANE_URL", "http://localhost:8000"),
        )
    else:
        core_store = store

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await core_store.initialize(seed=True)
        yield
        await core_store.close()

    app = FastAPI(
        title="Springfield Savings — Core Banking",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.store = core_store

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "core"}

    @app.get("/customers/{customer_id}/handles")
    async def get_handles(
        customer_id: str,
        agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
        request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
    ) -> Any:
        try:
            agent_name = await verify_agent_caller(
                core_store, agent_key, "handles:read", request_id=request_id
            )
            await verify_customer_scope(
                core_store,
                identity_token,
                expected_customer_id=customer_id,
                agent_name=agent_name,
                request_id=request_id,
            )
            return await get_customer_handles(core_store, customer_id)
        except (CoreAuthError, CoreRuleError) as exc:
            return _error_response(exc)

    @app.get("/customers/{customer_id}/facts")
    async def get_facts(
        customer_id: str,
        agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
        request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
    ) -> Any:
        try:
            agent_name = await verify_agent_caller(
                core_store, agent_key, "facts:read", request_id=request_id
            )
            await verify_customer_scope(
                core_store,
                identity_token,
                expected_customer_id=customer_id,
                agent_name=agent_name,
                request_id=request_id,
            )
            return await get_customer_facts(core_store, customer_id)
        except (CoreAuthError, CoreRuleError) as exc:
            return _error_response(exc)

    @app.post("/customers/{customer_id}/address")
    async def post_customer_address(
        customer_id: str,
        req: AddressUpdateRequest,
        agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
        approval_token: str | None = Header(default=None, alias=HEADER_APPROVAL),
        idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
        request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
    ) -> Any:
        try:
            agent_name = await verify_agent_caller(
                core_store, agent_key, "address:write", request_id=request_id
            )
            await verify_customer_scope(
                core_store,
                identity_token,
                expected_customer_id=customer_id,
                agent_name=agent_name,
                request_id=request_id,
            )
            return await update_customer_address(
                core_store,
                customer_id=customer_id,
                street=req.street,
                city=req.city,
                state=req.state,
                zip_code=req.zip_code,
                replace_mailing=req.replace_mailing,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                agent_name=agent_name,
                request_id=request_id,
            )
        except (CoreAuthError, CoreRuleError) as exc:
            return _error_response(exc)

    @app.post("/customers/{customer_id}/mail-hold")
    async def post_customer_mail_hold(
        customer_id: str,
        req: MailHoldCreateRequest,
        agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
        request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
    ) -> Any:
        try:
            agent_name = await verify_agent_caller(
                core_store, agent_key, "mail_hold:write", request_id=request_id
            )
            await verify_customer_scope(
                core_store,
                identity_token,
                expected_customer_id=customer_id,
                agent_name=agent_name,
                request_id=request_id,
            )
            return await create_mail_hold(
                core_store,
                customer_id=customer_id,
                start_date=req.start_date,
                end_date=req.end_date,
                request_id=request_id,
            )
        except (CoreAuthError, CoreRuleError) as exc:
            return _error_response(exc)

    @app.post("/accounts/open/fund")
    async def post_accounts_open_fund(
        req: AccountFundRequest,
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
                core_store,
                identity_token,
                expected_customer_id=None,
                agent_name=agent_name,
                request_id=request_id,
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
            return _error_response(exc)

    @app.post("/accounts/open")
    async def post_accounts_open(
        req: AccountOpenRequest,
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
                core_store,
                identity_token,
                expected_customer_id=None,
                agent_name=agent_name,
                request_id=request_id,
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
            return _error_response(exc)

    @app.post("/accounts/{account_id}/transfer")
    async def post_account_transfer(
        account_id: str,
        req: AccountTransferRequest,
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
                core_store,
                identity_token,
                expected_customer_id=None,
                agent_name=agent_name,
                request_id=request_id,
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
            return _error_response(exc)

    @app.post("/accounts/{account_id}/close")
    async def post_account_close(
        account_id: str,
        req: AccountCloseRequest,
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
                core_store,
                identity_token,
                expected_customer_id=None,
                agent_name=agent_name,
                request_id=request_id,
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
            return _error_response(exc)

    @app.post("/cards/{card_id}/cancel")
    async def post_card_cancel(
        card_id: str,
        req: CardCancelRequest | None = None,
        agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
        approval_token: str | None = Header(default=None, alias=HEADER_APPROVAL),
        idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
        request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
    ) -> Any:
        del req
        try:
            agent_name = await verify_agent_caller(
                core_store, agent_key, "cards:cancel", request_id=request_id
            )
            claims = await verify_customer_scope(
                core_store,
                identity_token,
                expected_customer_id=None,
                agent_name=agent_name,
                request_id=request_id,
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
            return _error_response(exc)

    @app.get("/reconciliation/cards")
    async def get_reconciliation_cards(
        agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
        request_id: str = Header(default="req_core", alias=HEADER_REQUEST_ID),
    ) -> Any:
        try:
            await verify_agent_caller(
                core_store, agent_key, "reconciliation:read", request_id=request_id
            )
            return await list_card_reconciliation(core_store)
        except (CoreAuthError, CoreRuleError) as exc:
            return _error_response(exc)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/reconciliation/receipts")
    async def get_reconciliation_receipts(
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
            return _error_response(exc)

    return app


def __getattr__(name: str) -> Any:
    if name == "app":
        return create_core_app()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8020"))
    uvicorn.run(create_core_app(), host="0.0.0.0", port=port)
