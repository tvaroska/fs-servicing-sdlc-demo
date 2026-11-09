"""FastAPI server for the Channel Service (`:8300`, Build Plan §3.6, `ADR-012`)."""

from __future__ import annotations

import os
import re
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
from bank.common.clients import ControlPlaneClient, RecordsClient, ServiceClientError
from bank.common.identity import IdentityClaims, IdentityTokenError, verify_identity_token
from bank.common.ids import HEADER_IDENTITY, new_request_id
from bank.common.store import SqlBackend
from bank.orchestrator.templates import format_otp_lockout, format_otp_retry

_CONTROL_PLANE_ROLE_ALLOWLIST: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "ops": (
        ("GET", re.compile(r"^queue$")),
        ("POST", re.compile(r"^queue/[^/]+/callback$")),
        ("POST", re.compile(r"^queue/[^/]+/decision$")),
    ),
    "risk": (
        ("GET", re.compile(r"^catalog$")),
        ("POST", re.compile(r"^catalog/vendor-cards$")),
        ("POST", re.compile(r"^catalog/[^/]+/review$")),
        ("POST", re.compile(r"^catalog/[^/]+/second-approval$")),
        ("POST", re.compile(r"^catalog/[^/]+/suspend$")),
    ),
    "coo": (
        ("GET", re.compile(r"^catalog$")),
        ("POST", re.compile(r"^catalog/vendor-cards$")),
        ("POST", re.compile(r"^catalog/[^/]+/review$")),
        ("POST", re.compile(r"^catalog/[^/]+/second-approval$")),
        ("POST", re.compile(r"^catalog/[^/]+/suspend$")),
    ),
    "auditor": (),
}

_RECORDS_ROLE_ALLOWLIST: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "ops": (
        ("GET", re.compile(r"^requests/[^/]+$")),
    ),
    "risk": (
        ("GET", re.compile(r"^auditor-check$")),
        ("GET", re.compile(r"^audit-export$")),
        ("GET", re.compile(r"^verify$")),
        ("GET", re.compile(r"^notices$")),
        ("GET", re.compile(r"^requests/[^/]+$")),
    ),
    "coo": (
        ("GET", re.compile(r"^auditor-check$")),
        ("GET", re.compile(r"^audit-export$")),
        ("GET", re.compile(r"^verify$")),
        ("GET", re.compile(r"^notices$")),
        ("GET", re.compile(r"^requests/[^/]+$")),
    ),
    "auditor": (
        ("GET", re.compile(r"^auditor-check$")),
        ("GET", re.compile(r"^audit-export$")),
        ("GET", re.compile(r"^verify$")),
        ("GET", re.compile(r"^notices$")),
        ("GET", re.compile(r"^requests/[^/]+$")),
    ),
}


def _is_proxy_route_allowed(
    allowlist: dict[str, tuple[tuple[str, re.Pattern[str]], ...]],
    *,
    role: str,
    method: str,
    subpath: str,
) -> bool:
    clean_path = subpath.strip("/")
    rules = allowlist.get(role, ())
    upper_method = method.upper()
    return any(m == upper_method and pat.match(clean_path) is not None for m, pat in rules)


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
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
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
    cp_typed = ControlPlaneClient.coerce(
        control_plane_client,
        base_url=control_plane_url,
        caller_service="channel",
    )
    rec_typed = RecordsClient.coerce(
        records_client,
        base_url=records_url,
        caller_service="channel",
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await conv_store.initialize()
        yield
        await orch_client.aclose()
        await cp_typed.aclose()
        await rec_typed.aclose()
        await conv_store.close()

    app = FastAPI(
        title="Springfield Savings — Channel Service",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.store = conv_store
    app.state.orchestrator_client = orch_client

    async def _fetch_cp_approval(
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

    async def _resume_if_approval_ready(
        conv: dict[str, Any],
        approval_id: str,
        identity_token: str,
    ) -> dict[str, Any] | None:
        appr = await _fetch_cp_approval(approval_id, identity_token=identity_token)
        if appr is None or appr.get("status") != "approved":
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
            return await conv_store.create_conversation(claims.sub)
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
            appr_model = await cp_typed.record_consent(
                req.approval_id,
                identity_token=token_str,
                decision=req.decision,
            )
            appr = appr_model.model_dump(mode="json", exclude_none=True)
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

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
            otp_model = await cp_typed.verify_otp(
                req.approval_id,
                code=req.code,
                identity_token=token_str,
            )
            otp_res = otp_model.model_dump(mode="json", exclude_none=True)
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

        is_locked = bool(otp_res.get("locked") or otp_res.get("status") == "locked")
        rem = int(otp_res.get("remaining_attempts") or otp_res.get("tries_left") or 0)
        if not otp_res.get("verified"):
            if is_locked:
                msg = format_otp_lockout()
                appr_locked = (
                    otp_res.get("approval")
                    or await _fetch_cp_approval(req.approval_id, identity_token=token_str)
                    or {}
                )
                req_id = str(appr_locked.get("request_id") or conv.get("latest_request_id") or "")
                orch_locked = await orch_client.send_message(
                    conversation_id=conversation_id,
                    identity_token=token_str,
                    request_id=req_id,
                    data={"event": "approval_locked", "approval_id": req.approval_id},
                    task_id=conv.get("active_task_id"),
                )
                next_task_id = orch_locked.get("task_id") or conv.get("active_task_id")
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

        appr = (
            otp_res.get("approval")
            or await _fetch_cp_approval(req.approval_id, identity_token=token_str)
            or {}
        )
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
        try:
            handoff_model = await cp_typed.create_handoff(
                request_id=req_id,
                conversation_id=conversation_id,
                customer_id=claims.sub,
                tag="customer_requested",
                summary=req.summary,
                details=req.details,
                caller_service="channel",
            )
            handoff = handoff_model.model_dump(mode="json")
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

        return {
            "conversation_id": conversation_id,
            "handoff": handoff,
        }

    @app.get("/catalog/approved")
    async def get_catalog_approved(
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            _, token_str = _require_customer(identity_token)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        try:
            entries = await cp_typed.list_approved_catalog(identity_token=token_str)
            return {"agents": [e.model_dump(mode="json") for e in entries]}
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

    @app.get("/notices")
    async def get_customer_notices(
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            claims, token_str = _require_customer(identity_token)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        try:
            res = await rec_typed.list_notices(identity_token=token_str, customer_id=claims.sub)
            payload = res.model_dump(mode="json")
            notices = list(payload.get("notices") or [])
            try:
                phone_msgs = await cp_typed.list_phone_outbox(
                    identity_token=token_str,
                    caller_service="channel",
                )
                for pm in phone_msgs:
                    notices.append(
                        {
                            "notice_id": f"phone_{pm['id']}",
                            "at": pm["at"],
                            "request_id": pm["request_id"],
                            "customer_id": pm["customer_id"],
                            "channel": "sms",
                            "destination": pm["destination"],
                            "subject": pm["subject"],
                            "body": pm["body"],
                            "body_hash": "",
                        }
                    )
            except ServiceClientError:
                pass
            return {"notices": notices}
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

    @app.get("/phone")
    async def get_customer_phone(
        identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> Any:
        try:
            _, token_str = _require_customer(identity_token)
        except IdentityTokenError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        try:
            phone_msgs = await cp_typed.list_phone_outbox(
                identity_token=token_str,
                caller_service="channel",
            )
            return {"messages": phone_msgs}
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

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
        if not _is_proxy_route_allowed(
            _CONTROL_PLANE_ROLE_ALLOWLIST,
            role=claims.role,
            method=request.method,
            subpath=subpath,
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": f"Role {claims.role!r} is not permitted on /{subpath}"},
            )

        body_bytes = await request.body()
        try:
            resp = await cp_typed.proxy_request(
                request.method,
                subpath,
                identity_token=identity_token,
                params=dict(request.query_params),
                content=body_bytes if body_bytes else None,
                content_type=request.headers.get("content-type", "application/json"),
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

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
        if not _is_proxy_route_allowed(
            _RECORDS_ROLE_ALLOWLIST,
            role=claims.role,
            method=request.method,
            subpath=subpath,
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": f"Role {claims.role!r} is not permitted on /{subpath}"},
            )

        body_bytes = await request.body()
        try:
            resp = await rec_typed.proxy_request(
                request.method,
                subpath,
                identity_token=identity_token,
                params=dict(request.query_params),
                content=body_bytes if body_bytes else None,
                content_type=request.headers.get("content-type", "application/json"),
            )
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except ServiceClientError as exc:
            return JSONResponse(
                status_code=exc.status_code or 502,
                content={"code": exc.code, "detail": exc.message},
            )

    return app


app = create_channel_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8300"))
    uvicorn.run(create_channel_app(), host="0.0.0.0", port=port)
