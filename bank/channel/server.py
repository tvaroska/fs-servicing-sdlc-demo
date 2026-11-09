"""FastAPI server for the Channel Service (`:8300`, Build Plan §3.6)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from bank.channel.conversations import (
    CHANNEL_METADATA,
    ConversationError,
    ConversationStore,
)
from bank.channel.orchestrator_client import OrchestratorClient
from bank.common.identity import IdentityClaims, IdentityTokenError, verify_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY, new_request_id
from bank.common.keys import load_service_keys
from bank.common.store import SqlBackend
from bank.control_plane.approvals import get_approval, record_consent
from bank.control_plane.otp import verify_otp_for_approval
from bank.control_plane.queue import open_handoff
from bank.control_plane.store import ControlPlaneStore
from bank.orchestrator.templates import format_otp_lockout, format_otp_retry
from bank.records.store import RecordsStore

DEFAULT_CONTROL_PLANE_URL = "http://localhost:8000"
DEFAULT_RECORDS_URL = "http://localhost:8010"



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


class OtpPostRequest(BaseModel):
    approval_id: str
    code: str


class HandoffPostRequest(BaseModel):
    summary: str = "Customer requested human specialist assistance"
    details: dict[str, Any] = Field(default_factory=dict)


def _require_customer(identity_token: str | None) -> tuple[IdentityClaims, str]:
    if not identity_token:
        raise IdentityTokenError("Missing x-fs-identity header")
    return verify_identity_token(identity_token, expected_role="customer"), identity_token


def create_channel_app(
    store: ConversationStore | None = None,
    *,
    database_url: str | None = None,
    orchestrator_client: OrchestratorClient | None = None,
    orchestrator_http_client: httpx.AsyncClient | None = None,
    orchestrator_url: str | None = None,
    control_plane_store: ControlPlaneStore | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
    records_store: RecordsStore | None = None,
    records_client: httpx.AsyncClient | None = None,
    records_url: str | None = None,
) -> FastAPI:

    """Create the Channel Service FastAPI application (`:8300`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_CHANNEL_DB_URL")
        backend = SqlBackend(CHANNEL_METADATA, db_url) if db_url else None
        conv_store = ConversationStore(backend=backend)
    else:
        conv_store = store

    orch_client = orchestrator_client or OrchestratorClient(
        http_client=orchestrator_http_client,
        orchestrator_url=orchestrator_url,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await conv_store.initialize()
        yield
        await conv_store.close()

    app = FastAPI(
        title="Springfield Savings — Channel Service",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.store = conv_store
    app.state.orchestrator_client = orch_client

    async def _fetch_cp_approval(approval_id: str) -> dict[str, Any] | None:
        if control_plane_store is not None:
            return await get_approval(control_plane_store, approval_id)
        if control_plane_client is not None:
            resp = await control_plane_client.get(f"/approvals/{approval_id}")
            return resp.json() if resp.status_code == 200 else None
        base: str = (
            control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            resp = await client.get(f"/approvals/{approval_id}")
            return resp.json() if resp.status_code == 200 else None

    async def _resume_if_approval_ready(
        conv: dict[str, Any],
        approval_id: str,
        identity_token: str,
    ) -> dict[str, Any] | None:
        appr = await _fetch_cp_approval(approval_id)
        if appr is None or appr.get("status") != "approved" or not appr.get("token"):
            return None

        req_id = str(appr.get("request_id") or conv["latest_request_id"])
        orch_res = await orch_client.send_message(
            conversation_id=str(conv["conversation_id"]),
            identity_token=identity_token,
            request_id=req_id,
            data={"event": "approval_ready", "approval_id": approval_id},
            task_id=conv.get("active_task_id"),
        )
        next_appr = orch_res.get("approval_card")
        next_appr_id = str(next_appr["approval_id"]) if isinstance(next_appr, dict) else None
        await conv_store.touch_conversation(
            str(conv["conversation_id"]),
            active_task_id=orch_res["task_id"],
            latest_request_id=req_id,
            pending_approval_id=next_appr_id,
        )
        await conv_store.append_update(
            str(conv["conversation_id"]),
            kind="approval_executed",
            payload=orch_res,
        )
        return orch_res

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "channel"}

    @app.post("/conversations")
    async def post_create_conversation(
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, _ = _require_customer(identity_token)
            row = await conv_store.create_conversation(claims.sub)
            return row
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

    @app.post("/conversations/{conversation_id}/messages")
    async def post_conversation_message(
        conversation_id: str,
        req: MessagePostRequest,
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, token_str = _require_customer(identity_token)
            conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        except ConversationError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"code": exc.code, "detail": exc.message},
            )

        # Reuse the active request_id while a multi-step plan/follow-up is in progress
        has_active_plan = bool(conv.get("active_task_id"))
        request_id = str(conv["latest_request_id"]) if has_active_plan else new_request_id()

        data_payload: dict[str, Any] | None = None
        if req.mode == "form" or req.workflow_type or req.skill:
            raw_form = dict(req.form_data or req.values or {})
            raw_form.pop("customer_id", None)
            data_payload = {
                "mode": "form",
                "skill": req.skill or req.workflow_type,
                "form_data": raw_form,
            }

        orch_res = await orch_client.send_message(
            conversation_id=conversation_id,
            identity_token=token_str,
            request_id=request_id,
            text=req.message,
            data=data_payload,
            task_id=conv.get("active_task_id"),
        )
        appr_card = orch_res.get("approval_card")
        pending_appr_id = str(appr_card["approval_id"]) if isinstance(appr_card, dict) else None

        await conv_store.touch_conversation(
            conversation_id,
            active_task_id=orch_res["task_id"],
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

    @app.get("/conversations/{conversation_id}/updates")
    async def get_conversation_updates(
        conversation_id: str,
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, token_str = _require_customer(identity_token)
            conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        except ConversationError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"code": exc.code, "detail": exc.message},
            )

        pending_id = conv.get("pending_approval_id")
        if pending_id:
            await _resume_if_approval_ready(conv, str(pending_id), token_str)
            conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)

        updates = await conv_store.list_updates(conversation_id)
        return {
            "conversation_id": conversation_id,
            "customer_id": claims.sub,
            "pending_approval_id": conv.get("pending_approval_id"),
            "updates": updates,
        }

    @app.post("/conversations/{conversation_id}/consent")
    async def post_conversation_consent(
        conversation_id: str,
        req: ConsentPostRequest,
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, token_str = _require_customer(identity_token)
            conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        except ConversationError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"code": exc.code, "detail": exc.message},
            )

        try:
            if control_plane_store is not None:
                appr = await record_consent(
                    control_plane_store,
                    approval_id=req.approval_id,
                    customer_id=claims.sub,
                    decision=req.decision,
                )
            elif control_plane_client is not None:
                resp = await control_plane_client.post(
                    f"/approvals/{req.approval_id}/consent",
                    headers={HEADER_IDENTITY: token_str},
                    json={"decision": req.decision},
                )
                if resp.status_code != 200:
                    return JSONResponse(status_code=resp.status_code, content=resp.json())
                appr = resp.json()
            else:
                base: str = (
                    control_plane_url
                    or os.getenv("FS_CONTROL_PLANE_URL")
                    or DEFAULT_CONTROL_PLANE_URL
                )
                async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                    resp = await client.post(
                        f"/approvals/{req.approval_id}/consent",
                        headers={HEADER_IDENTITY: token_str},
                        json={"decision": req.decision},
                    )
                    if resp.status_code != 200:
                        return JSONResponse(status_code=resp.status_code, content=resp.json())
                    appr = resp.json()
        except (KeyError, ValueError, PermissionError) as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})

        orch_res: dict[str, Any] | None = None
        if appr.get("status") == "approved":
            orch_res = await _resume_if_approval_ready(conv, req.approval_id, token_str)

        return {
            "conversation_id": conversation_id,
            "approval": appr,
            "orchestrator": orch_res,
        }

    @app.post("/conversations/{conversation_id}/otp")
    async def post_conversation_otp(
        conversation_id: str,
        req: OtpPostRequest,
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, token_str = _require_customer(identity_token)
            conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        except ConversationError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"code": exc.code, "detail": exc.message},
            )

        try:
            if control_plane_store is not None:
                otp_res = await verify_otp_for_approval(
                    control_plane_store,
                    approval_id=req.approval_id,
                    customer_id=claims.sub,
                    code=req.code,
                )
            elif control_plane_client is not None:
                resp = await control_plane_client.post(
                    f"/approvals/{req.approval_id}/otp/verify",
                    headers={HEADER_IDENTITY: token_str},
                    json={"code": req.code},
                )
                if resp.status_code != 200:
                    return JSONResponse(status_code=resp.status_code, content=resp.json())
                otp_res = resp.json()
            else:
                base = (
                    control_plane_url
                    or os.getenv("FS_CONTROL_PLANE_URL")
                    or DEFAULT_CONTROL_PLANE_URL
                )
                async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                    resp = await client.post(
                        f"/approvals/{req.approval_id}/otp/verify",
                        headers={HEADER_IDENTITY: token_str},
                        json={"code": req.code},
                    )
                    if resp.status_code != 200:
                        return JSONResponse(status_code=resp.status_code, content=resp.json())
                    otp_res = resp.json()
        except (KeyError, ValueError, PermissionError) as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})

        is_locked = bool(otp_res.get("locked") or otp_res.get("status") == "locked")
        rem = int(otp_res.get("remaining_attempts") or otp_res.get("tries_left") or 0)
        if not otp_res.get("verified"):
            if is_locked:
                msg = format_otp_lockout()
                appr_locked = (
                    otp_res.get("approval") or await _fetch_cp_approval(req.approval_id) or {}
                )
                req_id = str(appr_locked.get("request_id") or conv.get("latest_request_id") or "")
                try:
                    orch_locked = await orch_client.send_message(
                        conversation_id=conversation_id,
                        identity_token=token_str,
                        request_id=req_id,
                        data={"event": "approval_locked", "approval_id": req.approval_id},
                        task_id=conv.get("active_task_id"),
                    )
                    next_task_id = orch_locked.get("task_id") or conv.get("active_task_id")
                except (httpx.HTTPError, RuntimeError, ValueError, KeyError):
                    orch_locked = None
                    next_task_id = conv.get("active_task_id")
                await conv_store.touch_conversation(
                    conversation_id,
                    active_task_id=next_task_id,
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
            msg = format_otp_retry(rem)
            return {
                "conversation_id": conversation_id,
                "verified": False,
                "locked": False,
                "remaining_attempts": rem,
                "message": msg,
                "approval": otp_res.get("approval"),
            }

        appr = otp_res.get("approval") or await _fetch_cp_approval(req.approval_id) or {}
        orch_res: dict[str, Any] | None = None
        if appr.get("status") == "approved" or otp_res.get("approval_status") == "approved":
            orch_res = await _resume_if_approval_ready(conv, req.approval_id, token_str)

        return {
            "conversation_id": conversation_id,
            "verified": True,
            "locked": False,
            "remaining_attempts": rem,
            "approval": appr,
            "orchestrator": orch_res,
        }

    @app.post("/conversations/{conversation_id}/handoff")
    async def post_conversation_handoff(
        conversation_id: str,
        req: HandoffPostRequest,
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, _ = _require_customer(identity_token)
            conv = await conv_store.get_conversation_for_customer(conversation_id, claims.sub)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        except ConversationError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"code": exc.code, "detail": exc.message},
            )

        req_id = str(conv["latest_request_id"])
        if control_plane_store is not None:
            handoff = await open_handoff(
                control_plane_store,
                request_id=req_id,
                conversation_id=conversation_id,
                customer_id=claims.sub,
                tag="customer_requested",
                summary=req.summary,
                details=req.details,
            )
        else:
            svc_key = load_service_keys()["channel"]
            headers = {HEADER_SERVICE_KEY: svc_key}
            body = {
                "request_id": req_id,
                "conversation_id": conversation_id,
                "customer_id": claims.sub,
                "tag": "customer_requested",
                "summary": req.summary,
                "details": req.details,
            }
            if control_plane_client is not None:
                resp = await control_plane_client.post("/handoffs", json=body, headers=headers)
                handoff = resp.json()
            else:
                base = (
                    control_plane_url
                    or os.getenv("FS_CONTROL_PLANE_URL")
                    or DEFAULT_CONTROL_PLANE_URL
                )
                async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                    resp = await client.post("/handoffs", json=body, headers=headers)
                    handoff = resp.json()

        return {
            "conversation_id": conversation_id,
            "handoff": handoff,
        }

    @app.get("/catalog/approved")
    async def get_catalog_approved(
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            _require_customer(identity_token)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        if control_plane_store is not None:
            entries = await control_plane_store.backend.select_rows(
                "catalog",
                where={"status": "approved"},
                order_by="name",
            )
            return {"agents": entries}
        if control_plane_client is not None:
            resp = await control_plane_client.get("/catalog/approved")
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        base: str = (
            control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            resp = await client.get("/catalog/approved")
            return JSONResponse(status_code=resp.status_code, content=resp.json())

    @app.get("/notices")
    async def get_customer_notices(
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, token_str = _require_customer(identity_token)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        if records_store is not None:
            notices = await records_store.list_notices(customer_id=claims.sub)
            return {"notices": notices}
        headers = {HEADER_IDENTITY: token_str}
        if records_client is not None:
            resp = await records_client.get(
                "/notices", params={"customer": claims.sub}, headers=headers
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        base: str = records_url or os.getenv("FS_RECORDS_URL") or DEFAULT_RECORDS_URL
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            resp = await client.get(
                "/notices", params={"customer": claims.sub}, headers=headers
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())

    @app.api_route("/proxy/control-plane/{subpath:path}", methods=["GET", "POST"])
    async def proxy_control_plane(
        subpath: str,
        request: Request,
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        if not identity_token:
            return JSONResponse(status_code=401, content={"detail": "Missing x-fs-identity"})
        try:
            claims = verify_identity_token(identity_token)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        if claims.role == "customer":
            return JSONResponse(status_code=403, content={"detail": "Staff role required"})

        base: str = (
            control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        headers = {HEADER_IDENTITY: identity_token}
        body_bytes = await request.body()
        if body_bytes:
            headers["content-type"] = request.headers.get("content-type", "application/json")
        target_client = control_plane_client
        if target_client is not None:
            resp = await target_client.request(
                request.method,
                f"/{subpath}",
                params=dict(request.query_params),
                content=body_bytes if body_bytes else None,
                headers=headers,
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
            resp = await client.request(
                request.method,
                f"/{subpath}",
                params=dict(request.query_params),
                content=body_bytes if body_bytes else None,
                headers=headers,
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())

    @app.api_route("/proxy/records/{subpath:path}", methods=["GET", "POST"])
    async def proxy_records(
        subpath: str,
        request: Request,
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        if not identity_token:
            return JSONResponse(status_code=401, content={"detail": "Missing x-fs-identity"})
        try:
            claims = verify_identity_token(identity_token)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        if claims.role == "customer":
            return JSONResponse(status_code=403, content={"detail": "Staff role required"})

        base: str = records_url or os.getenv("FS_RECORDS_URL") or DEFAULT_RECORDS_URL
        headers = {HEADER_IDENTITY: identity_token}
        body_bytes = await request.body()
        if body_bytes:
            headers["content-type"] = request.headers.get("content-type", "application/json")
        target_client = records_client
        if target_client is not None:
            resp = await target_client.request(
                request.method,
                f"/{subpath}",
                params=dict(request.query_params),
                content=body_bytes if body_bytes else None,
                headers=headers,
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
            resp = await client.request(
                request.method,
                f"/{subpath}",
                params=dict(request.query_params),
                content=body_bytes if body_bytes else None,
                headers=headers,
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())

    return app


app = create_channel_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8300"))
    uvicorn.run(create_channel_app(), host="0.0.0.0", port=port)

