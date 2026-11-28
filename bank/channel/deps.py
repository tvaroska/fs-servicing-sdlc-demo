"""FastAPI dependencies and conversation resumption helpers for the Channel service."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from bank.channel.conversations import ConversationError, ConversationStore
from bank.channel.orchestrator_client import OrchestratorClient
from bank.common.clients import ControlPlaneClient, RecordsClient, ServiceClientError
from bank.common.http_auth import make_role_dependency, verify_identity_or_raise
from bank.common.identity import AGENT_IDENTITY_AUDIENCE, IdentityClaims


def get_conv_store(request: Request) -> ConversationStore:
    store: ConversationStore = request.app.state.store
    return store


def get_orch_client(request: Request) -> OrchestratorClient:
    client: OrchestratorClient = request.app.state.orchestrator_client
    return client


def get_channel_cp_client(request: Request) -> ControlPlaneClient:
    client: ControlPlaneClient = request.app.state.cp_client
    return client


def get_channel_rec_client(request: Request) -> RecordsClient:
    client: RecordsClient = request.app.state.records_client
    return client


def conversation_error_response(exc: ConversationError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.code, "detail": exc.message},
    )


def upstream_error_response(exc: ServiceClientError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code or 502,
        content={"code": exc.code, "detail": exc.message},
    )


async def fetch_cp_approval(
    cp_typed: ControlPlaneClient,
    approval_id: str,
    identity_token: str | None = None,
) -> dict[str, Any] | None:
    try:
        appr = await cp_typed.get_approval(
            approval_id,
            caller_service="channel",
            identity_token=identity_token,
        )
        return appr.model_dump(mode="json")
    except ServiceClientError:
        return None


def resolve_agent_identity_token(
    agent_identity_header: str | None,
    *,
    customer_claims: IdentityClaims,
    fallback_token: str,
) -> str:
    """Validate optional `x-fs-agent-identity` (audience-bound for agents) or fall back."""
    if not agent_identity_header or not agent_identity_header.strip():
        return fallback_token
    agent_claims = verify_identity_or_raise(
        agent_identity_header,
        expected_role="customer",
        expected_audience=AGENT_IDENTITY_AUDIENCE,
    )
    if agent_claims.sub != customer_claims.sub or agent_claims.sid != customer_claims.sid:
        raise HTTPException(
            status_code=403,
            detail="Agent identity token does not match customer session",
        )
    return agent_identity_header.strip()


async def resume_if_approval_ready(
    conv_store: ConversationStore,
    orch_client: OrchestratorClient,
    cp_typed: ControlPlaneClient,
    *,
    conv: dict[str, Any],
    approval_id: str,
    identity_token: str,
    agent_identity_token: str | None = None,
) -> dict[str, Any] | None:
    appr = await fetch_cp_approval(cp_typed, approval_id, identity_token=identity_token)
    if appr is None or appr.get("status") != "approved":
        return None

    conv_id = str(conv["conversation_id"])
    if not await conv_store.claim_pending_approval(conv_id, approval_id):
        return None

    req_id = str(appr.get("request_id") or conv["latest_request_id"])
    try:
        orch_res = await orch_client.send_message(
            conversation_id=conv_id,
            identity_token=agent_identity_token or identity_token,
            request_id=req_id,
            data={"event": "approval_ready", "approval_id": approval_id},
            task_id=conv.get("active_task_id"),
        )
    except Exception:
        await conv_store.touch_conversation(conv_id, pending_approval_id=approval_id)
        raise
    next_appr = orch_res.get("approval_card")
    next_appr_id = str(next_appr["approval_id"]) if isinstance(next_appr, dict) else None
    next_active_task = orch_res["task_id"] if orch_res.get("status") == "input_required" else None
    await conv_store.touch_conversation(
        conv_id,
        active_task_id=next_active_task,
        latest_request_id=req_id,
        pending_approval_id=next_appr_id,
    )
    await conv_store.append_update(
        conv_id,
        kind="approval_executed",
        payload=orch_res,
    )
    return orch_res


ConvStoreDep = Annotated[ConversationStore, Depends(get_conv_store)]
OrchClientDep = Annotated[OrchestratorClient, Depends(get_orch_client)]
CpClientDep = Annotated[ControlPlaneClient, Depends(get_channel_cp_client)]
RecClientDep = Annotated[RecordsClient, Depends(get_channel_rec_client)]
CustomerAuth = Annotated[tuple[IdentityClaims, str], Depends(make_role_dependency({"customer"}))]
