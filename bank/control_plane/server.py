"""FastAPI server for the Control Plane (`:8000`, Build Plan §3.2)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from bank.common.identity import IdentityClaims, IdentityTokenError, Role, verify_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.store import SqlBackend
from bank.control_plane.approvals import create_approval, record_customer_consent
from bank.control_plane.catalog import (
    register_internal_agent,
    review_catalog_agent,
    second_approve_catalog_agent,
    suspend_catalog_agent,
    upload_vendor_card,
)
from bank.control_plane.otp import (
    has_valid_plan_otp_window,
    send_approval_otp,
    verify_approval_otp,
)
from bank.control_plane.queue import (
    create_handoff,
    list_staff_queue,
    log_staff_callback,
    record_staff_decision,
)
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore


def _make_role_checker(allowed_roles: set[Role]) -> Any:
    def dependency(
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> IdentityClaims:
        if not identity_header:
            raise HTTPException(status_code=401, detail="Missing x-fs-identity header")
        try:
            return verify_identity_token(identity_header, expected_role=allowed_roles)
        except IdentityTokenError as exc:
            status = 403 if "Role" in str(exc) else 401
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    return dependency


CustomerClaims = Annotated[IdentityClaims, Depends(_make_role_checker({"customer"}))]
RiskClaims = Annotated[IdentityClaims, Depends(_make_role_checker({"risk"}))]
CooClaims = Annotated[IdentityClaims, Depends(_make_role_checker({"coo"}))]
RiskOrCooClaims = Annotated[IdentityClaims, Depends(_make_role_checker({"risk", "coo"}))]
OpsOrRiskOrCooClaims = Annotated[
    IdentityClaims, Depends(_make_role_checker({"ops", "risk", "coo"}))
]
StaffClaims = Annotated[
    IdentityClaims, Depends(_make_role_checker({"ops", "risk", "coo", "auditor"}))
]


class CatalogRegisterRequest(BaseModel):
    card: dict[str, Any]
    image_digest: str
    auto_approve: bool = False
    request_id: str = "req_deploy"


class VendorCardUploadRequest(BaseModel):
    card: dict[str, Any]
    request_id: str = "req_catalog"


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


class OtpSendRequest(BaseModel):
    fixed_code: str | None = None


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
            records_url=os.getenv("FS_RECORDS_URL"),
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

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "control_plane"}

    # --- Catalog API ---

    @app.post("/catalog/register")
    async def post_catalog_register(req: CatalogRegisterRequest) -> dict[str, Any]:
        try:
            return await register_internal_agent(
                cp_store,
                card=req.card,
                image_digest=req.image_digest,
                auto_approve=req.auto_approve,
                request_id=req.request_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/catalog/vendor-cards")
    async def post_vendor_card(
        req: VendorCardUploadRequest,
        claims: OpsOrRiskOrCooClaims,
    ) -> dict[str, Any]:
        try:
            return await upload_vendor_card(
                cp_store,
                card=req.card,
                staff_id=claims.sub,
                request_id=req.request_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/catalog/{name}/review")
    async def post_catalog_review(
        name: str,
        req: CatalogReviewRequest,
        claims: RiskClaims,
    ) -> dict[str, Any]:
        try:
            return await review_catalog_agent(
                cp_store,
                name=name,
                reviewer_id=claims.sub,
                decision=req.decision,
                data_scopes=req.data_scopes,
                request_id=req.request_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/catalog/{name}/second-approval")
    async def post_catalog_second_approval(
        name: str,
        req: CatalogSecondApprovalRequest,
        claims: CooClaims,
    ) -> dict[str, Any]:
        try:
            return await second_approve_catalog_agent(
                cp_store,
                name=name,
                approver_id=claims.sub,
                decision=req.decision,
                reason=req.reason,
                request_id=req.request_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/catalog/{name}/suspend")
    async def post_catalog_suspend(
        name: str,
        req: CatalogSuspendRequest,
        claims: RiskOrCooClaims,
    ) -> dict[str, Any]:
        try:
            return await suspend_catalog_agent(
                cp_store,
                name=name,
                staff_id=claims.sub,
                reason=req.reason,
                request_id=req.request_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/catalog")
    async def get_catalog() -> dict[str, Any]:
        entries = await cp_store.backend.select_rows("catalog", order_by="name")
        return {"agents": entries}

    @app.get("/catalog/approved")
    async def get_catalog_approved() -> dict[str, Any]:
        entries = await cp_store.backend.select_rows(
            "catalog",
            where={"status": "approved"},
            order_by="name",
        )
        return {"agents": entries}

    @app.get("/catalog/revoked-keys")
    async def get_revoked_keys() -> dict[str, Any]:
        rows = await cp_store.backend.select_rows("revoked_keys", order_by="key_value")
        return {
            "revoked_keys": [r["key_value"] for r in rows],
            "entries": rows,
        }

    # --- Policy & Approvals API ---

    @app.post("/policy/decide")
    async def post_policy_decide(req: PolicyDecideRequest) -> dict[str, Any]:
        reused = None
        if req.customer_id and req.conversation_id:
            reused = await has_valid_plan_otp_window(
                cp_store,
                customer_id=req.customer_id,
                conversation_id=req.conversation_id,
            )
        try:
            decision = cp_store.policy.decide(
                req.action,
                req.facts,
                recent_otp_verified=reused is not None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await cp_store.record_event(
            request_id=req.request_id,
            conversation_id=req.conversation_id or "conv_system",
            event_type="policy_decided",
            actor_kind="service",
            actor_id="control_plane",
            data=decision.model_dump(mode="json"),
        )
        return decision.model_dump(mode="json")

    @app.post("/approvals")
    async def post_approvals(req: ApprovalCreateRequest) -> dict[str, Any]:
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
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/approvals/{approval_id}")
    async def get_approval(approval_id: str) -> dict[str, Any]:
        row = await cp_store.backend.select_one("approvals", where={"approval_id": approval_id})
        if row is None:
            raise HTTPException(status_code=404, detail=f"Approval {approval_id!r} not found")
        result = dict(row)
        result.pop("otp_code", None)
        return result

    @app.post("/approvals/{approval_id}/consent")
    async def post_approval_consent(
        approval_id: str,
        claims: CustomerClaims,
    ) -> dict[str, Any]:
        try:
            return await record_customer_consent(
                cp_store,
                approval_id,
                customer_id=claims.sub,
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
    ) -> dict[str, Any]:
        try:
            return await send_approval_otp(
                cp_store,
                approval_id,
                fixed_code=req.fixed_code if req else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/approvals/{approval_id}/otp/verify")
    async def post_approval_otp_verify(
        approval_id: str,
        req: OtpVerifyRequest,
    ) -> dict[str, Any]:
        try:
            res = await verify_approval_otp(cp_store, approval_id, req.code)
            if res.get("verified"):
                appr = await _finalize_after_otp(cp_store, approval_id)
                res["approval_status"] = appr["status"]
                res["token"] = appr.get("token")
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/approvals/{approval_id}/staff")
    async def post_approval_staff(
        approval_id: str,
        req: StaffDecisionRequest,
        claims: OpsOrRiskOrCooClaims,
    ) -> dict[str, Any]:
        try:
            return await record_staff_decision(
                cp_store,
                approval_id,
                staff_id=claims.sub,
                decision=req.decision,
                reason=req.reason,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Staff Queue API ---

    @app.get("/queue")
    async def get_queue(
        claims: StaffClaims,
    ) -> dict[str, Any]:
        del claims
        return await list_staff_queue(cp_store)

    @app.post("/queue/{approval_id}/callback")
    async def post_queue_callback(
        approval_id: str,
        req: CallbackLogRequest,
        claims: OpsOrRiskOrCooClaims,
    ) -> dict[str, Any]:
        try:
            return await log_staff_callback(
                cp_store,
                approval_id,
                staff_id=claims.sub,
                outcome=req.outcome,
                notes=req.notes,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/queue/{approval_id}/decide")
    async def post_queue_decide(
        approval_id: str,
        req: StaffDecisionRequest,
        claims: OpsOrRiskOrCooClaims,
    ) -> dict[str, Any]:
        try:
            return await record_staff_decision(
                cp_store,
                approval_id,
                staff_id=claims.sub,
                decision=req.decision,
                reason=req.reason,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/queue/{approval_id}/decision")
    async def post_queue_decision(
        approval_id: str,
        req: StaffDecisionRequest,
        claims: OpsOrRiskOrCooClaims,
    ) -> Any:
        try:
            return await record_staff_decision(
                cp_store,
                approval_id,
                staff_id=claims.sub,
                decision=req.decision,
                reason=req.reason,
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
    async def post_handoffs(req: HandoffCreateRequest) -> dict[str, Any]:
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


async def _finalize_after_otp(store: ControlPlaneStore, approval_id: str) -> dict[str, Any]:
    from bank.control_plane.approvals import _finalize_approval_if_ready

    return await _finalize_approval_if_ready(store, approval_id)


app = create_control_plane_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(create_control_plane_app(), host="0.0.0.0", port=port)

