"""Policy decision, approval lifecycle, consent, and OTP step-up routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from bank.common.clients.control_plane import (
    ApprovalRecordModel,
    OtpSendResponseModel,
    OtpVerifyResponseModel,
    PolicyDecisionModel,
)
from bank.common.http_auth import verify_identity_or_raise
from bank.common.identity import AGENT_OR_BANK_AUDIENCES, IdentityTokenError, verify_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.control_plane.approvals import create_approval, get_approval, record_customer_consent
from bank.control_plane.deps import (
    ApprovalCreatorService,
    ChannelCallerService,
    CustomerAuth,
    PolicyCallerService,
    StoreDep,
    resolve_cp_caller,
)
from bank.control_plane.otp import send_approval_otp, verify_approval_otp
from bank.control_plane.policy import decide_and_record

router = APIRouter()


class PolicyDecideRequest(BaseModel):
    action: str
    facts: dict[str, Any] = Field(default_factory=dict)
    values: dict[str, Any] = Field(default_factory=dict)
    customer_id: str | None = None
    conversation_id: str | None = None
    request_id: str = "req_policy"


class ApprovalCreateRequest(BaseModel):
    request_id: str
    conversation_id: str
    customer_id: str
    specialist: str
    action: str
    values: dict[str, Any]
    facts: dict[str, Any] = Field(default_factory=dict)
    planned_actions: list[str] = Field(default_factory=list)


class ConsentRequest(BaseModel):
    decision: str = "approve"
    values_hash: str | None = None


class OtpVerifyRequest(BaseModel):
    code: str


@router.post("/policy/decide", response_model=PolicyDecisionModel)
async def post_policy_decide(
    req: PolicyDecideRequest,
    cp_store: StoreDep,
    _caller: PolicyCallerService,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> dict[str, Any]:
    decision = await decide_and_record(
        cp_store,
        action=req.action,
        facts=req.facts,
        values=req.values,
        request_id=req.request_id,
        conversation_id=req.conversation_id or "conv_system",
        customer_id=req.customer_id,
        identity_token=identity_header,
    )
    return decision.model_dump(mode="json")


@router.post("/approvals", response_model=ApprovalRecordModel, response_model_exclude_unset=True)
async def post_approvals(
    req: ApprovalCreateRequest,
    cp_store: StoreDep,
    _caller: ApprovalCreatorService,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> dict[str, Any]:
    if identity_header:
        claims = verify_identity_or_raise(
            identity_header,
            expected_role="customer",
            expected_audience=AGENT_OR_BANK_AUDIENCES,
        )
        if claims.sub != req.customer_id:
            raise HTTPException(
                status_code=403,
                detail="Identity token subject does not match approval customer_id",
            )
    try:
        return await create_approval(
            cp_store,
            request_id=req.request_id,
            conversation_id=req.conversation_id,
            customer_id=req.customer_id,
            specialist=req.specialist,
            action=req.action,
            values=req.values,
            facts=req.facts,
            planned_actions=req.planned_actions,
            identity_token=identity_header,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/approvals/{approval_id}",
    response_model=ApprovalRecordModel,
    response_model_exclude_unset=True,
)
async def get_approval_route(
    approval_id: str,
    request: Request,
    cp_store: StoreDep,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> dict[str, Any]:
    caller_svc = await resolve_cp_caller(request, service_key)
    include_token = False
    customer_owner: str | None = None
    if caller_svc == "orchestrator":
        include_token = True
    elif caller_svc == "channel":
        claims = verify_identity_or_raise(
            identity_header,
            expected_role="customer",
            missing_detail="Channel requires customer x-fs-identity token to read approval",
        )
        customer_owner = claims.sub
    elif caller_svc is not None:
        raise HTTPException(status_code=403, detail="Service not permitted")
    elif identity_header:
        claims = verify_identity_or_raise(
            identity_header, expected_role={"customer", "ops", "risk", "coo"}
        )
        if claims.role == "customer":
            customer_owner = claims.sub
    else:
        raise HTTPException(status_code=401, detail="Authentication required")

    row = await get_approval(cp_store, approval_id, include_token=include_token)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id!r} not found")
    if customer_owner is not None and row.get("customer_id") != customer_owner:
        raise HTTPException(status_code=403, detail="Customer does not own this approval")
    return row


@router.post(
    "/approvals/{approval_id}/consent",
    response_model=ApprovalRecordModel,
    response_model_exclude_unset=True,
)
async def post_approval_consent(
    approval_id: str,
    cp_store: StoreDep,
    _caller: ChannelCallerService,
    auth: CustomerAuth,
    req: ConsentRequest | None = None,
) -> dict[str, Any]:
    claims, id_tok = auth
    decision = req.decision if req is not None else "approve"
    values_hash = req.values_hash if req is not None else None
    try:
        return await record_customer_consent(
            cp_store,
            approval_id,
            customer_id=claims.sub,
            decision=decision,
            values_hash=values_hash,
            identity_token=id_tok,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/approvals/{approval_id}/otp/send", response_model=OtpSendResponseModel)
async def post_approval_otp_send(
    approval_id: str,
    request: Request,
    cp_store: StoreDep,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> dict[str, Any]:
    caller_svc = await resolve_cp_caller(request, service_key)
    owner_customer: str | None = None
    if caller_svc == "orchestrator":
        if identity_header:
            try:
                owner_customer = verify_identity_token(
                    identity_header,
                    expected_role={"customer"},
                    expected_audience=AGENT_OR_BANK_AUDIENCES,
                ).sub
            except IdentityTokenError:
                owner_customer = None
    elif caller_svc == "channel":
        owner_customer = verify_identity_or_raise(
            identity_header,
            expected_role="customer",
            missing_detail="Channel requires customer x-fs-identity token to send OTP",
        ).sub
    elif caller_svc is not None:
        raise HTTPException(status_code=403, detail="Service not permitted")
    elif identity_header:
        owner_customer = verify_identity_or_raise(identity_header, expected_role={"customer"}).sub
    else:
        raise HTTPException(status_code=401, detail="Authentication required")

    try:
        return await send_approval_otp(cp_store, approval_id, customer_id=owner_customer)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/approvals/{approval_id}/otp/verify",
    response_model=OtpVerifyResponseModel,
    response_model_exclude_unset=True,
)
async def post_approval_otp_verify(
    approval_id: str,
    req: OtpVerifyRequest,
    cp_store: StoreDep,
    _caller: ChannelCallerService,
    auth: CustomerAuth,
) -> dict[str, Any]:
    claims, id_tok = auth
    try:
        return await verify_approval_otp(
            cp_store,
            approval_id,
            req.code,
            customer_id=claims.sub,
            identity_token=id_tok,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
