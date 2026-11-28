"""Staff operations queue, call-back gate, staff decisions, and handoff routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from bank.common.clients.control_plane import (
    ApprovalRecordModel,
    HandoffRecordModel,
    StaffCallbackRecordModel,
    StaffQueueResponseModel,
)
from bank.control_plane.deps import HandoffCallerService, OpsOrRiskOrCooAuth, StoreDep
from bank.control_plane.queue import (
    create_handoff,
    list_staff_queue,
    log_staff_callback,
    record_staff_decision,
)

router = APIRouter()


class CallbackLogRequest(BaseModel):
    outcome: str = "reached"
    notes: str | None = None


class StaffDecisionRequest(BaseModel):
    decision: str
    reason: str | None = None


class HandoffCreateRequest(BaseModel):
    request_id: str
    conversation_id: str = "conv_system"
    customer_id: str
    tag: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)


@router.get("/queue", response_model=StaffQueueResponseModel)
async def get_queue(
    cp_store: StoreDep,
    _auth: OpsOrRiskOrCooAuth,
) -> dict[str, Any]:
    return await list_staff_queue(cp_store)


@router.post("/queue/{approval_id}/callback", response_model=StaffCallbackRecordModel)
async def post_queue_callback(
    approval_id: str,
    req: CallbackLogRequest,
    cp_store: StoreDep,
    auth: OpsOrRiskOrCooAuth,
) -> dict[str, Any]:
    claims, id_tok = auth
    try:
        return await log_staff_callback(
            cp_store,
            approval_id,
            staff_id=claims.sub,
            outcome=req.outcome,
            notes=req.notes,
            identity_token=id_tok,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/queue/{approval_id}/decision",
    response_model=ApprovalRecordModel,
    response_model_exclude_unset=True,
)
async def post_queue_decision(
    approval_id: str,
    req: StaffDecisionRequest,
    cp_store: StoreDep,
    auth: OpsOrRiskOrCooAuth,
) -> Any:
    claims, id_tok = auth
    try:
        return await record_staff_decision(
            cp_store,
            approval_id,
            staff_id=claims.sub,
            decision=req.decision,
            reason=req.reason,
            identity_token=id_tok,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        msg = str(exc)
        code = (
            "callback_required_before_approve" if "call-back" in msg else "invalid_staff_decision"
        )
        return JSONResponse(
            status_code=409,
            content={"code": code, "message": msg, "detail": msg},
        )


@router.post("/handoffs", response_model=HandoffRecordModel)
async def post_handoffs(
    req: HandoffCreateRequest,
    cp_store: StoreDep,
    _caller: HandoffCallerService,
) -> dict[str, Any]:
    try:
        return await create_handoff(
            cp_store,
            request_id=req.request_id,
            conversation_id=req.conversation_id,
            customer_id=req.customer_id,
            tag=req.tag,
            summary=req.summary,
            details=req.details,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
