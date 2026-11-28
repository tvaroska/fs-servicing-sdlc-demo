"""Customer conversation, chat/form turn, consent, OTP, and handoff routes (`:8300`)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Header
from pydantic import BaseModel, Field

from bank.channel.conversations import ConversationError
from bank.channel.deps import (
    ConvStoreDep,
    CpClientDep,
    CustomerAuth,
    OrchClientDep,
    conversation_error_response,
    fetch_cp_approval,
    resolve_agent_identity_token,
    resume_if_approval_ready,
    upstream_error_response,
)
from bank.common.clients import ServiceClientError
from bank.common.ids import HEADER_AGENT_IDENTITY, new_request_id
from bank.common.templates import format_otp_lockout, format_otp_retry

router = APIRouter()


class MessagePostRequest(BaseModel):
    message: str | None = None
    mode: str | None = None
    skill: str | None = None
    workflow_type: str | None = None
    form_data: dict[str, Any] | None = None
    values: dict[str, Any] | None = None


class ConsentPostRequest(BaseModel):
    approval_id: str
    decision: Literal["approve", "reject"] = "approve"
    values_hash: str | None = None


class OtpPostRequest(BaseModel):
    approval_id: str
    code: str


class HandoffPostRequest(BaseModel):
    summary: str = "Customer requested human specialist assistance"
    details: dict[str, Any] = Field(default_factory=dict)


@router.post("/conversations")
async def post_create_conversation(
    conv_store: ConvStoreDep,
    auth: CustomerAuth,
) -> Any:
    claims, _ = auth
    return await conv_store.create_conversation(claims.sub)


@router.post("/conversations/{conversation_id}/messages")
async def post_conversation_message(
    conversation_id: str,
    req: MessagePostRequest,
    conv_store: ConvStoreDep,
    orch_client: OrchClientDep,
    auth: CustomerAuth,
    agent_identity_header: str | None = Header(default=None, alias=HEADER_AGENT_IDENTITY),
) -> Any:
    claims, token_str = auth
    agent_token = resolve_agent_identity_token(
        agent_identity_header, customer_claims=claims, fallback_token=token_str
    )
    try:
        conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
    except ConversationError as exc:
        return conversation_error_response(exc)

    is_form = bool(req.mode == "form" or req.workflow_type or req.skill)
    reuse_active_request = (
        not is_form and bool(conv.get("active_task_id")) and not conv.get("pending_approval_id")
    )
    request_id = str(conv["latest_request_id"]) if reuse_active_request else new_request_id()

    data_payload: dict[str, Any] | None = None
    if is_form:
        raw_form = {
            k: str(v) if type(v) is int else v
            for k, v in (req.form_data or req.values or {}).items()
            if k != "customer_id"
        }
        data_payload = {
            "mode": "form",
            "skill": req.skill or req.workflow_type,
            "form_data": raw_form,
        }

    orch_res = await orch_client.send_message(
        conversation_id=conversation_id,
        identity_token=agent_token,
        request_id=request_id,
        text=req.message,
        data=data_payload,
        task_id=conv.get("active_task_id") if reuse_active_request else None,
    )
    appr_card = orch_res.get("approval_card")
    pending_appr_id = str(appr_card["approval_id"]) if isinstance(appr_card, dict) else None
    next_active_task = orch_res["task_id"] if orch_res.get("status") == "input_required" else None

    await conv_store.touch_conversation(
        conversation_id,
        active_task_id=next_active_task,
        latest_request_id=request_id,
        pending_approval_id=pending_appr_id,
    )
    await conv_store.append_update(
        conversation_id,
        kind="assistant_message",
        payload=orch_res,
    )
    return {
        "conversation_id": conversation_id,
        "request_id": request_id,
        "customer_id": claims.sub,
        **orch_res,
    }


@router.get("/conversations/{conversation_id}/updates")
async def get_conversation_updates(
    conversation_id: str,
    conv_store: ConvStoreDep,
    orch_client: OrchClientDep,
    cp_typed: CpClientDep,
    auth: CustomerAuth,
    agent_identity_header: str | None = Header(default=None, alias=HEADER_AGENT_IDENTITY),
) -> Any:
    claims, token_str = auth
    agent_token = resolve_agent_identity_token(
        agent_identity_header, customer_claims=claims, fallback_token=token_str
    )
    try:
        conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
    except ConversationError as exc:
        return conversation_error_response(exc)

    pending_id = conv.get("pending_approval_id")
    if pending_id:
        await resume_if_approval_ready(
            conv_store,
            orch_client,
            cp_typed,
            conv=conv,
            approval_id=str(pending_id),
            identity_token=token_str,
            agent_identity_token=agent_token,
        )
        conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)

    updates = await conv_store.list_updates(conversation_id)
    return {
        "conversation_id": conversation_id,
        "customer_id": claims.sub,
        "pending_approval_id": conv.get("pending_approval_id"),
        "updates": updates,
    }


@router.post("/conversations/{conversation_id}/consent")
async def post_conversation_consent(
    conversation_id: str,
    req: ConsentPostRequest,
    conv_store: ConvStoreDep,
    orch_client: OrchClientDep,
    cp_typed: CpClientDep,
    auth: CustomerAuth,
    agent_identity_header: str | None = Header(default=None, alias=HEADER_AGENT_IDENTITY),
) -> Any:
    claims, token_str = auth
    agent_token = resolve_agent_identity_token(
        agent_identity_header, customer_claims=claims, fallback_token=token_str
    )
    try:
        conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
    except ConversationError as exc:
        return conversation_error_response(exc)

    try:
        appr_model = await cp_typed.record_consent(
            req.approval_id,
            identity_token=token_str,
            decision=req.decision,
            values_hash=req.values_hash,
        )
        appr = appr_model.model_dump(mode="json", exclude_none=True)
    except ServiceClientError as exc:
        return upstream_error_response(exc)

    orch_res = (
        await resume_if_approval_ready(
            conv_store,
            orch_client,
            cp_typed,
            conv=conv,
            approval_id=req.approval_id,
            identity_token=token_str,
            agent_identity_token=agent_token,
        )
        if appr.get("status") == "approved"
        else None
    )
    return {
        "conversation_id": conversation_id,
        "approval": appr,
        "orchestrator": orch_res,
    }


@router.post("/conversations/{conversation_id}/otp")
async def post_conversation_otp(
    conversation_id: str,
    req: OtpPostRequest,
    conv_store: ConvStoreDep,
    orch_client: OrchClientDep,
    cp_typed: CpClientDep,
    auth: CustomerAuth,
    agent_identity_header: str | None = Header(default=None, alias=HEADER_AGENT_IDENTITY),
) -> Any:
    claims, token_str = auth
    agent_token = resolve_agent_identity_token(
        agent_identity_header, customer_claims=claims, fallback_token=token_str
    )
    try:
        conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
    except ConversationError as exc:
        return conversation_error_response(exc)

    try:
        otp_model = await cp_typed.verify_otp(
            req.approval_id, code=req.code, identity_token=token_str
        )
        otp_res = otp_model.model_dump(mode="json", exclude_none=True)
    except ServiceClientError as exc:
        return upstream_error_response(exc)

    is_locked = bool(otp_res.get("locked") or otp_res.get("status") == "locked")
    rem = int(otp_res.get("remaining_attempts") or otp_res.get("tries_left") or 0)
    if not otp_res.get("verified"):
        if not is_locked:
            return {
                "conversation_id": conversation_id,
                "verified": False,
                "locked": False,
                "remaining_attempts": rem,
                "message": format_otp_retry(rem),
                "approval": otp_res.get("approval"),
            }
        msg = format_otp_lockout()
        appr_locked = (
            otp_res.get("approval")
            or await fetch_cp_approval(cp_typed, req.approval_id, identity_token=token_str)
            or {}
        )
        req_id = str(appr_locked.get("request_id") or conv.get("latest_request_id") or "")
        orch_locked = await orch_client.send_message(
            conversation_id=conversation_id,
            identity_token=agent_token,
            request_id=req_id,
            data={"event": "approval_locked", "approval_id": req.approval_id},
            task_id=conv.get("active_task_id"),
        )
        await conv_store.touch_conversation(
            conversation_id,
            active_task_id=None,
            latest_request_id=req_id,
            pending_approval_id=None,
        )
        await conv_store.append_update(
            conversation_id,
            kind="approval_locked",
            payload={"approval_id": req.approval_id, "message": msg},
        )
        return {
            "conversation_id": conversation_id,
            "verified": False,
            "locked": True,
            "remaining_attempts": 0,
            "message": msg,
            "approval": appr_locked or otp_res.get("approval"),
            "orchestrator": orch_locked,
        }

    appr = (
        otp_res.get("approval")
        or await fetch_cp_approval(cp_typed, req.approval_id, identity_token=token_str)
        or {}
    )
    orch_res = (
        await resume_if_approval_ready(
            conv_store,
            orch_client,
            cp_typed,
            conv=conv,
            approval_id=req.approval_id,
            identity_token=token_str,
            agent_identity_token=agent_token,
        )
        if (appr.get("status") == "approved" or otp_res.get("approval_status") == "approved")
        else None
    )
    return {
        "conversation_id": conversation_id,
        "verified": True,
        "locked": False,
        "remaining_attempts": rem,
        "approval": appr,
        "orchestrator": orch_res,
    }


@router.post("/conversations/{conversation_id}/handoff")
async def post_conversation_handoff(
    conversation_id: str,
    req: HandoffPostRequest,
    conv_store: ConvStoreDep,
    cp_typed: CpClientDep,
    auth: CustomerAuth,
) -> Any:
    claims, _ = auth
    try:
        conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
    except ConversationError as exc:
        return conversation_error_response(exc)

    try:
        handoff = await cp_typed.create_handoff(
            request_id=str(conv["latest_request_id"]),
            conversation_id=conversation_id,
            customer_id=claims.sub,
            tag="customer_requested",
            summary=req.summary,
            details=req.details,
            caller_service="channel",
        )
        return {"conversation_id": conversation_id, "handoff": handoff.model_dump(mode="json")}
    except ServiceClientError as exc:
        return upstream_error_response(exc)
