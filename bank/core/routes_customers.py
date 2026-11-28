"""Customer facts, handles, address, and mail-hold routes for Core Banking."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from bank.common.clients.core import CustomerFactsResponse, CustomerHandlesResponse, ReceiptModel
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.core.address import get_customer_facts, update_customer_address
from bank.core.auth import CoreAuthError, verify_agent_caller, verify_customer_scope
from bank.core.handles import get_customer_handles
from bank.core.mail_hold import create_mail_hold
from bank.core.mutations import CoreRuleError
from bank.core.store import CoreStore

router = APIRouter()


def get_core_store(request: Request) -> CoreStore:
    store: CoreStore = request.app.state.store
    return store


StoreDep = Annotated[CoreStore, Depends(get_core_store)]


def core_error_response(exc: CoreAuthError | CoreRuleError) -> JSONResponse:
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


class AddressUpdateRequest(BaseModel):
    street: str
    city: str
    state: str
    zip_code: str
    replace_mailing: bool = False


class MailHoldCreateRequest(BaseModel):
    start_date: str
    end_date: str
    idempotency_key: str | None = None


@router.get("/customers/{customer_id}/handles", response_model=CustomerHandlesResponse)
async def get_handles(
    customer_id: str,
    core_store: StoreDep,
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
        return core_error_response(exc)


@router.get("/customers/{customer_id}/facts", response_model=CustomerFactsResponse)
async def get_facts(
    customer_id: str,
    core_store: StoreDep,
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
            allow_control_plane_staff=True,
        )
        return await get_customer_facts(core_store, customer_id)
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)


@router.post("/customers/{customer_id}/address", response_model=ReceiptModel)
async def post_customer_address(
    customer_id: str,
    req: AddressUpdateRequest,
    core_store: StoreDep,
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
        return core_error_response(exc)


@router.post("/customers/{customer_id}/mail-hold", response_model=ReceiptModel)
async def post_customer_mail_hold(
    customer_id: str,
    req: MailHoldCreateRequest,
    core_store: StoreDep,
    agent_key: str | None = Header(default=None, alias=HEADER_AGENT_KEY),
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    idempotency_step: str | None = Header(default=None, alias=HEADER_IDEMPOTENCY_STEP),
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
            idempotency_key=req.idempotency_key or idempotency_step,
        )
    except (CoreAuthError, CoreRuleError) as exc:
        return core_error_response(exc)
