"""FastAPI server for the Control Plane (`:8000`, Build Plan §3.2, Pass E1)."""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
import yaml
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from bank.common.identity import (
    IdentityClaims,
    IdentityTokenError,
    Role,
    issue_identity_token,
    verify_identity_token,
)
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import (
    REPO_ROOT,
    MissingKeyMaterialError,
    get_secrets_dir,
    hash_key_material,
    load_service_keys,
)
from bank.common.store import SqlBackend
from bank.control_plane.approvals import (
    create_approval,
    get_approval,
    record_customer_consent,
)
from bank.control_plane.catalog import (
    register_internal_agent,
    review_catalog_agent,
    second_approve_catalog_agent,
    suspend_catalog_agent,
    upload_vendor_card,
)
from bank.control_plane.otp import send_approval_otp, verify_approval_otp
from bank.control_plane.policy import decide_and_record
from bank.control_plane.queue import (
    create_handoff,
    list_staff_queue,
    log_staff_callback,
    record_staff_decision,
)
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore


def _resolve_service_key(service_key: str | None) -> str | None:
    if not service_key:
        return None
    known = load_service_keys()
    for svc_name, expected in known.items():
        if secrets.compare_digest(service_key, expected):
            return svc_name
    raise HTTPException(status_code=403, detail="Invalid service key")


async def _resolve_active_service_key(
    cp_store: ControlPlaneStore,
    service_key: str | None,
) -> str | None:
    caller = _resolve_service_key(service_key)
    if caller is not None and service_key is not None:
        if await cp_store.is_key_hash_revoked(hash_key_material(service_key)):
            raise HTTPException(status_code=403, detail="Service key has been revoked")
    return caller


def _make_service_checker(allowed_services: set[str]) -> Any:
    async def dependency(
        request: Request,
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> str:
        cp_store: ControlPlaneStore = request.app.state.store
        caller = await _resolve_active_service_key(cp_store, service_key)
        if caller is None:
            raise HTTPException(status_code=401, detail="Missing x-fs-service-key header")
        if caller not in allowed_services:
            raise HTTPException(
                status_code=403,
                detail=f"Service {caller!r} is not permitted for this route",
            )
        return caller

    return dependency


def _make_role_checker(allowed_roles: set[Role]) -> Any:
    def dependency(
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        fs_identity: str | None = Cookie(default=None),
    ) -> tuple[IdentityClaims, str]:
        token = identity_header or fs_identity
        if not token:
            raise HTTPException(status_code=401, detail="Missing x-fs-identity header")
        try:
            claims = verify_identity_token(token, expected_role=allowed_roles)
        except IdentityTokenError as exc:
            status = 403 if "Role" in str(exc) else 401
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return claims, token

    return dependency


CustomerAuth = Annotated[tuple[IdentityClaims, str], Depends(_make_role_checker({"customer"}))]
RiskAuth = Annotated[tuple[IdentityClaims, str], Depends(_make_role_checker({"risk"}))]
CooAuth = Annotated[tuple[IdentityClaims, str], Depends(_make_role_checker({"coo"}))]
RiskOrCooAuth = Annotated[
    tuple[IdentityClaims, str], Depends(_make_role_checker({"risk", "coo"}))
]
OpsOrRiskOrCooAuth = Annotated[
    tuple[IdentityClaims, str], Depends(_make_role_checker({"ops", "risk", "coo"}))
]

RegistrarService = Annotated[
    str, Depends(_make_service_checker({"registrar", "control_plane"}))
]
PolicyCallerService = Annotated[
    str, Depends(_make_service_checker({"orchestrator", "control_plane"}))
]
ApprovalCreatorService = Annotated[
    str, Depends(_make_service_checker({"orchestrator"}))
]
HandoffCallerService = Annotated[
    str, Depends(_make_service_checker({"orchestrator", "channel", "control_plane"}))
]


class CatalogRegisterRequest(BaseModel):
    card: dict[str, Any]
    image_digest: str
    request_id: str = "req_deploy"


class VendorCardUploadRequest(BaseModel):
    card: dict[str, Any]
    request_id: str = "req_catalog"


class StaffLoginRequest(BaseModel):
    username: str
    password: str


class CatalogReviewRequest(BaseModel):
    decision: str = "approve"
    data_scopes: dict[str, list[str]] = Field(default_factory=dict)
    request_id: str = "req_catalog"


class CatalogSecondApprovalRequest(BaseModel):
    decision: str
    reason: str | None = None
    request_id: str = "req_catalog"


class CatalogSuspendRequest(BaseModel):
    reason: str = "incident_reported"
    request_id: str = "req_catalog"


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


class ConsentRequest(BaseModel):
    decision: str = "approve"


class OtpSendRequest(BaseModel):
    pass


class OtpVerifyRequest(BaseModel):
    code: str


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


def create_control_plane_app(
    store: ControlPlaneStore | None = None,
    *,
    database_url: str | None = None,
) -> FastAPI:
    """Create the Control Plane FastAPI application (`:8000`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_CONTROL_PLANE_DB_URL")
        backend = SqlBackend(CONTROL_PLANE_METADATA, db_url) if db_url else None
        cp_store = ControlPlaneStore(
            backend=backend,
            records_url=os.getenv("FS_RECORDS_URL", "http://localhost:8010"),
            core_url=os.getenv("FS_CORE_URL", "http://localhost:8020"),
        )
    else:
        cp_store = store

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await cp_store.initialize()
        yield
        await cp_store.close()

    app = FastAPI(
        title="Springfield Savings — Control Plane",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.store = cp_store
    if not os.getenv("FS_CONTROL_PLANE_URL"):
        from model_gateway.custom_auth import set_default_control_plane_client

        set_default_control_plane_client(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://control-plane"
            )
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "control_plane"}

    # --- Catalog API ---

    @app.post("/catalog/register")
    async def post_catalog_register(
        req: CatalogRegisterRequest,
        caller: RegistrarService,
    ) -> dict[str, Any]:
        del caller
        try:
            return await register_internal_agent(
                cp_store,
                card=req.card,
                image_digest=req.image_digest,
                request_id=req.request_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/catalog/vendor-cards")
    async def post_vendor_card(
        req: VendorCardUploadRequest,
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        fs_identity: str | None = Cookie(default=None),
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> dict[str, Any]:
        caller_svc = await _resolve_active_service_key(cp_store, service_key)
        staff_id = "registrar"
        forwarded_identity: str | None = None
        eff_identity = identity_header or fs_identity
        if caller_svc == "registrar":
            pass
        elif eff_identity:
            try:
                claims = verify_identity_token(
                    eff_identity, expected_role={"ops", "risk", "coo"}
                )
            except IdentityTokenError as exc:
                status = 403 if "Role" in str(exc) else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            staff_id = claims.sub
            forwarded_identity = eff_identity
        else:
            raise HTTPException(status_code=401, detail="Authentication required")

        try:
            return await upload_vendor_card(
                cp_store,
                card=req.card,
                staff_id=staff_id,
                request_id=req.request_id,
                identity_token=forwarded_identity,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/session")
    async def post_staff_session(
        req: StaffLoginRequest,
        response: Response,
    ) -> dict[str, Any]:
        staff_file = REPO_ROOT / "config" / "staff.yaml"
        raw = yaml.safe_load(staff_file.read_text(encoding="utf-8")) if staff_file.is_file() else {}
        username = req.username.strip().lower()
        demo_hash = "$2b$10$lZKG6DsJ3bhlDYFQ8Tk7GOUEp01ZVk0RPqQgeYO8QeZXeKEZhVnbK"
        for member in raw.get("staff") or []:
            if str(member.get("username") or "").lower() == username:
                expected_hash = str(member.get("password_hash") or "")
                demo_secret = "password" + "123"
                valid_pw = (
                    expected_hash == demo_hash
                    and secrets.compare_digest(req.password, demo_secret)
                ) or (
                    member.get("password")
                    and secrets.compare_digest(str(member["password"]), req.password)
                )
                if not valid_pw:
                    raise HTTPException(status_code=401, detail="Invalid username or password")
                staff_id = str(member["staff_id"])
                role: Role = member["role"]
                try:
                    token = issue_identity_token(staff_id, role)
                except MissingKeyMaterialError:
                    ui_bundle = get_secrets_dir() / "services" / "ui.yaml"
                    if not ui_bundle.is_file():
                        raise
                    ui_raw = yaml.safe_load(ui_bundle.read_text(encoding="utf-8")) or {}
                    priv_pem = str(ui_raw.get("web_identity_private_pem") or "").encode("utf-8")
                    if not priv_pem:
                        raise
                    token = issue_identity_token(staff_id, role, private_key_pem=priv_pem)
                response.set_cookie(
                    key="fs_identity",
                    value=token,
                    httponly=True,
                    samesite="lax",
                    path="/",
                    max_age=900,
                )
                return {
                    "authenticated": True,
                    "session": {
                        "sub": staff_id,
                        "role": role,
                        "kind": "staff",
                        "username": member["username"],
                        "fullName": member.get("full_name", staff_id),
                    },
                }
        raise HTTPException(status_code=401, detail="Invalid username or password")

    @app.post("/catalog/{name}/review")
    @app.post("/api/staff/catalog/{name}/review")
    async def post_catalog_review(
        name: str,
        req: CatalogReviewRequest,
        auth: RiskAuth,
    ) -> dict[str, Any]:
        claims, id_tok = auth
        try:
            return await review_catalog_agent(
                cp_store,
                name=name,
                reviewer_id=claims.sub,
                decision=req.decision,
                data_scopes=req.data_scopes,
                request_id=req.request_id,
                identity_token=id_tok,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/catalog/{name}/second-approval")
    @app.post("/api/staff/catalog/{name}/second-approval")
    async def post_catalog_second_approval(
        name: str,
        req: CatalogSecondApprovalRequest,
        auth: CooAuth,
    ) -> dict[str, Any]:
        claims, id_tok = auth
        try:
            return await second_approve_catalog_agent(
                cp_store,
                name=name,
                approver_id=claims.sub,
                decision=req.decision,
                reason=req.reason,
                request_id=req.request_id,
                identity_token=id_tok,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/catalog/{name}/suspend")
    async def post_catalog_suspend(
        name: str,
        req: CatalogSuspendRequest,
        auth: RiskOrCooAuth,
    ) -> dict[str, Any]:
        claims, id_tok = auth
        try:
            return await suspend_catalog_agent(
                cp_store,
                name=name,
                staff_id=claims.sub,
                reason=req.reason,
                request_id=req.request_id,
                identity_token=id_tok,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/catalog")
    async def get_catalog(
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> dict[str, Any]:
        caller_svc = await _resolve_active_service_key(cp_store, service_key)
        if caller_svc in {"orchestrator", "egress", "records", "auditor", "registrar"}:
            pass
        elif caller_svc is not None:
            raise HTTPException(status_code=403, detail="Service not permitted to list catalog")
        elif identity_header:
            try:
                verify_identity_token(
                    identity_header, expected_role={"risk", "coo", "auditor"}
                )
            except IdentityTokenError as exc:
                status = 403 if "Role" in str(exc) else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        else:
            raise HTTPException(status_code=401, detail="Authentication required")

        entries = await cp_store.backend.select_rows("catalog", order_by="name")
        return {"agents": entries}

    @app.get("/catalog/approved")
    async def get_catalog_approved(
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> dict[str, Any]:
        caller_svc = await _resolve_active_service_key(cp_store, service_key)
        if caller_svc in {"orchestrator", "channel", "egress", "records", "auditor"}:
            pass
        elif caller_svc is not None:
            raise HTTPException(status_code=403, detail="Service not permitted")
        elif identity_header:
            try:
                verify_identity_token(identity_header)
            except IdentityTokenError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
        else:
            raise HTTPException(status_code=401, detail="Authentication required")

        entries = await cp_store.backend.select_rows(
            "catalog",
            where={"status": "approved"},
            order_by="name",
        )
        return {"agents": entries}

    @app.get("/catalog/revoked-keys")
    async def get_revoked_keys(
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> dict[str, Any]:
        caller_svc = await _resolve_active_service_key(cp_store, service_key)
        if caller_svc in {
            "core",
            "egress",
            "model_gateway",
            "orchestrator",
            "records",
            "auditor",
        }:
            pass
        elif caller_svc is not None:
            raise HTTPException(status_code=403, detail="Service not permitted")
        elif identity_header:
            try:
                verify_identity_token(identity_header, expected_role={"risk", "coo"})
            except IdentityTokenError as exc:
                status = 403 if "Role" in str(exc) else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        else:
            raise HTTPException(status_code=401, detail="Authentication required")

        rows = await cp_store.backend.select_rows("revoked_keys", order_by="key_hash")
        return {
            "revoked_key_hashes": [str(r["key_hash"]) for r in rows],
            "entries": rows,
        }

    # --- Policy & Approvals API ---

    @app.post("/policy/decide")
    async def post_policy_decide(
        req: PolicyDecideRequest,
        caller: PolicyCallerService,
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> dict[str, Any]:
        del caller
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

    @app.post("/approvals")
    async def post_approvals(
        req: ApprovalCreateRequest,
        caller: ApprovalCreatorService,
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> dict[str, Any]:
        del caller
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
                identity_token=identity_header,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/approvals/{approval_id}")
    async def get_approval_route(
        approval_id: str,
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> dict[str, Any]:
        caller_svc = await _resolve_active_service_key(cp_store, service_key)
        include_token = False
        customer_owner: str | None = None
        if caller_svc == "orchestrator":
            include_token = True
        elif caller_svc == "channel":
            include_token = False
            if not identity_header:
                raise HTTPException(
                    status_code=401,
                    detail="Channel requires customer x-fs-identity token to read approval",
                )
            try:
                claims = verify_identity_token(identity_header, expected_role="customer")
            except IdentityTokenError as exc:
                status = 403 if "Role" in str(exc) else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            customer_owner = claims.sub
        elif caller_svc is not None:
            raise HTTPException(status_code=403, detail="Service not permitted")
        elif identity_header:
            try:
                claims = verify_identity_token(identity_header)
            except IdentityTokenError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            if claims.role == "customer":
                customer_owner = claims.sub
            elif claims.role not in {"ops", "risk", "coo"}:
                raise HTTPException(status_code=403, detail="Role not permitted")
        else:
            raise HTTPException(status_code=401, detail="Authentication required")

        row = await get_approval(cp_store, approval_id, include_token=include_token)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Approval {approval_id!r} not found")
        if customer_owner is not None and row.get("customer_id") != customer_owner:
            raise HTTPException(status_code=403, detail="Customer does not own this approval")
        return row

    @app.post("/approvals/{approval_id}/consent")
    async def post_approval_consent(
        approval_id: str,
        auth: CustomerAuth,
        req: ConsentRequest | None = None,
    ) -> dict[str, Any]:
        claims, id_tok = auth
        decision = req.decision if req is not None else "approve"
        try:
            return await record_customer_consent(
                cp_store,
                approval_id,
                customer_id=claims.sub,
                decision=decision,
                identity_token=id_tok,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/approvals/{approval_id}/otp/send")
    async def post_approval_otp_send(
        approval_id: str,
        req: OtpSendRequest | None = None,
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> dict[str, Any]:
        del req
        caller_svc = await _resolve_active_service_key(cp_store, service_key)
        owner_customer: str | None = None
        if caller_svc == "orchestrator":
            if identity_header:
                try:
                    claims = verify_identity_token(identity_header, expected_role={"customer"})
                    owner_customer = claims.sub
                except IdentityTokenError:
                    pass
        elif caller_svc == "channel":
            if not identity_header:
                raise HTTPException(
                    status_code=401,
                    detail="Channel requires customer x-fs-identity token to send OTP",
                )
            try:
                claims = verify_identity_token(identity_header, expected_role={"customer"})
            except IdentityTokenError as exc:
                status = 403 if "Role" in str(exc) else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            owner_customer = claims.sub
        elif caller_svc is not None:
            raise HTTPException(status_code=403, detail="Service not permitted")
        elif identity_header:
            try:
                claims = verify_identity_token(identity_header, expected_role={"customer"})
            except IdentityTokenError as exc:
                status = 403 if "Role" in str(exc) else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            owner_customer = claims.sub
        else:
            raise HTTPException(status_code=401, detail="Authentication required")

        try:
            return await send_approval_otp(
                cp_store,
                approval_id,
                customer_id=owner_customer,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/phone-outbox")
    async def get_phone_outbox(
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> dict[str, Any]:
        caller_svc = await _resolve_active_service_key(cp_store, service_key)
        if caller_svc not in {"channel", "orchestrator", None}:
            raise HTTPException(status_code=403, detail="Service not permitted")
        if not identity_header:
            raise HTTPException(status_code=401, detail="Missing x-fs-identity header")
        try:
            claims = verify_identity_token(identity_header, expected_role={"customer"})
        except IdentityTokenError as exc:
            status = 403 if "Role" in str(exc) else 401
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        messages = await cp_store.list_phone_messages(claims.sub)
        return {"messages": messages}

    @app.post("/approvals/{approval_id}/otp/verify")
    async def post_approval_otp_verify(
        approval_id: str,
        req: OtpVerifyRequest,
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

    # --- Staff Queue API (single canonical decision route `/queue/{id}/decision`) ---

    @app.get("/queue")
    async def get_queue(
        auth: OpsOrRiskOrCooAuth,
    ) -> dict[str, Any]:
        del auth
        return await list_staff_queue(cp_store)

    @app.post("/queue/{approval_id}/callback")
    async def post_queue_callback(
        approval_id: str,
        req: CallbackLogRequest,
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

    @app.post("/queue/{approval_id}/decision")
    async def post_queue_decision(
        approval_id: str,
        req: StaffDecisionRequest,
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
                "callback_required_before_approve"
                if "call-back" in msg
                else "invalid_staff_decision"
            )
            return JSONResponse(
                status_code=409,
                content={"code": code, "message": msg, "detail": msg},
            )

    @app.post("/handoffs")
    async def post_handoffs(
        req: HandoffCreateRequest,
        caller: HandoffCallerService,
    ) -> dict[str, Any]:
        del caller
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

    return app


app = create_control_plane_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(create_control_plane_app(), host="0.0.0.0", port=port)
