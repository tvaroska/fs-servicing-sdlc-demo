"""Append-only write routes and prompt-retention purge route for `bank.records`."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException

from bank.common.canonical import hmac_customer_id
from bank.common.clients import ServiceClientError
from bank.common.clients.records import PurgeRetentionResponse
from bank.common.events import (
    AgentInboundRecord,
    AgentInboundWrite,
    AgentOutboundRecord,
    AgentOutboundWrite,
    AuditEventCreate,
    AuditEventRecord,
    EventActor,
    ModelCallRecord,
    ModelCallWrite,
    NoticeRecord,
    NoticeWrite,
    OutsideCallRecord,
    OutsideCallWrite,
)
from bank.common.http_auth import verify_identity_or_raise
from bank.common.identity import AGENT_OR_BANK_AUDIENCES
from bank.common.ids import HEADER_IDENTITY
from bank.records.deps import (
    EVENT_WRITER_SERVICES,
    NOTICE_WRITER_SERVICES,
    PURGE_CALLER_SERVICES,
    SERVICE_ALLOWED_EVENT_TYPES,
    SPECIALIST_CALLER_SERVICES,
    ServiceCaller,
    StoreDep,
)
from bank.records.retention import purge_expired_prompts

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/events", response_model=AuditEventRecord)
async def post_event(
    payload: AuditEventCreate,
    records_store: StoreDep,
    caller: ServiceCaller,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> dict[str, Any]:
    if caller not in EVENT_WRITER_SERVICES:
        raise HTTPException(
            status_code=403,
            detail=f"Service {caller!r} is not permitted to write audit events",
        )
    allowed_types = SERVICE_ALLOWED_EVENT_TYPES.get(caller, frozenset())
    if payload.type not in allowed_types:
        raise HTTPException(
            status_code=403,
            detail=f"Service {caller!r} is not permitted to write event type {payload.type!r}",
        )
    if payload.type == "catalog_baseline_approved":
        if identity_header:
            raise HTTPException(
                status_code=400,
                detail="catalog_baseline_approved must be attributed to deployer, not staff",
            )
        bound_actor = EventActor(kind="service", id="deployer")
    elif identity_header:
        id_claims = verify_identity_or_raise(
            identity_header, expected_audience=AGENT_OR_BANK_AUDIENCES
        )
        actor_kind: Literal["customer", "staff"] = (
            "customer" if id_claims.role == "customer" else "staff"
        )
        bound_actor = EventActor(kind=actor_kind, id=id_claims.sub)
    else:
        bound_actor = EventActor(kind="service", id=caller)

    try:
        return await records_store.append_event(
            payload, bound_actor=bound_actor, caller_service=caller
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ServiceClientError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Catalog version stamp lookup failed closed: {exc.message}",
        ) from exc


@router.post("/model-calls", response_model=ModelCallRecord)
async def post_model_call(
    payload: ModelCallWrite,
    records_store: StoreDep,
    caller: ServiceCaller,
) -> dict[str, Any]:
    if caller != "model_gateway":
        raise HTTPException(
            status_code=403,
            detail="Only model_gateway may write to /model-calls",
        )
    return await records_store.log_model_call(payload.model_dump(mode="json"))


@router.post("/outside-calls", response_model=OutsideCallRecord)
async def post_outside_call(
    payload: OutsideCallWrite,
    records_store: StoreDep,
    caller: ServiceCaller,
) -> dict[str, Any]:
    if caller != "egress":
        raise HTTPException(
            status_code=403,
            detail="Only egress may write to /outside-calls",
        )
    try:
        return await records_store.log_outside_call(payload.model_dump(mode="json"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/agent-outbound", response_model=AgentOutboundRecord)
async def post_agent_outbound(
    payload: AgentOutboundWrite,
    records_store: StoreDep,
    caller: ServiceCaller,
) -> dict[str, Any]:
    if caller != "orchestrator":
        raise HTTPException(
            status_code=403,
            detail="Only orchestrator may write to /agent-outbound",
        )
    return await records_store.log_agent_outbound(payload.model_dump(mode="json"))


@router.post("/agent-inbound", response_model=AgentInboundRecord)
async def post_agent_inbound(
    payload: AgentInboundWrite,
    records_store: StoreDep,
    caller: ServiceCaller,
) -> dict[str, Any]:
    if caller not in SPECIALIST_CALLER_SERVICES:
        raise HTTPException(
            status_code=403,
            detail=f"Service {caller!r} is not an internal specialist",
        )
    return await records_store.log_agent_inbound(
        payload.model_dump(mode="json"),
        bound_agent=caller,
    )


@router.post("/notices", response_model=NoticeRecord)
async def post_notice(
    payload: NoticeWrite,
    records_store: StoreDep,
    caller: ServiceCaller,
) -> dict[str, Any]:
    if caller not in NOTICE_WRITER_SERVICES:
        raise HTTPException(
            status_code=403,
            detail=f"Service {caller!r} is not permitted to write notices",
        )
    logger.info("Recording notice for customer=%s", hmac_customer_id(payload.customer_id))
    return await records_store.add_notice(payload.model_dump(mode="json", exclude_none=True))


@router.post("/retention/purge", response_model=PurgeRetentionResponse)
async def post_retention_purge(
    records_store: StoreDep,
    caller: ServiceCaller,
) -> dict[str, int]:
    if caller not in PURGE_CALLER_SERVICES:
        raise HTTPException(
            status_code=403,
            detail=f"Service {caller!r} is not permitted to purge prompts",
        )
    purged = await purge_expired_prompts(records_store)
    return {"purged_model_calls": purged}
