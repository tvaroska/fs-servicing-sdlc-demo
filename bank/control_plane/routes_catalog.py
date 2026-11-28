"""Agent catalog registration, baseline, four-eyes review, and revocation routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from bank.common.clients.control_plane import (
    CatalogEntryModel,
    CatalogListResponse,
    RevokedKeysResponse,
)
from bank.common.http_auth import verify_identity_or_raise
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.control_plane.catalog import (
    BaselineConflictError,
    CatalogConflictError,
    register_internal_agent,
    review_catalog_agent,
    second_approve_catalog_agent,
    suspend_catalog_agent,
    upload_vendor_card,
    verify_and_apply_baseline,
)
from bank.control_plane.deps import (
    CooAuth,
    RegistrarService,
    RiskAuth,
    RiskOrCooAuth,
    StoreDep,
    resolve_cp_caller,
)

router = APIRouter()


class CatalogRegisterRequest(BaseModel):
    card: dict[str, Any]
    image_digest: str
    request_id: str = "req_deploy"


class VendorCardUploadRequest(BaseModel):
    card: dict[str, Any]
    request_id: str = "req_catalog"


class CatalogBaselineRequest(BaseModel):
    manifest: dict[str, Any]
    signature: str
    request_id: str = "req_deploy"


class CatalogReviewRequest(BaseModel):
    card_sha: str = Field(min_length=1)
    decision: str = "approve"
    data_scopes: dict[str, list[str]] = Field(default_factory=dict)
    request_id: str = "req_catalog"


class CatalogSecondApprovalRequest(BaseModel):
    card_sha: str = Field(min_length=1)
    decision: str
    reason: str | None = None
    request_id: str = "req_catalog"


class CatalogSuspendRequest(BaseModel):
    reason: str = "incident_reported"
    request_id: str = "req_catalog"


@router.post("/catalog/register", response_model=CatalogEntryModel)
async def post_catalog_register(
    req: CatalogRegisterRequest,
    cp_store: StoreDep,
    _caller: RegistrarService,
) -> dict[str, Any]:
    try:
        return await register_internal_agent(
            cp_store,
            card=req.card,
            image_digest=req.image_digest,
            request_id=req.request_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/catalog/baseline", response_model=CatalogListResponse)
async def post_catalog_baseline(
    req: CatalogBaselineRequest,
    cp_store: StoreDep,
    _caller: RegistrarService,
) -> dict[str, Any]:
    try:
        rows = await verify_and_apply_baseline(
            cp_store,
            manifest=req.manifest,
            signature=req.signature,
            request_id=req.request_id,
        )
        return {"agents": rows, "policy_hash": cp_store.policy.policy_hash}
    except BaselineConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/catalog/vendor-cards", response_model=CatalogEntryModel)
async def post_vendor_card(
    request: Request,
    req: VendorCardUploadRequest,
    cp_store: StoreDep,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> dict[str, Any]:
    caller_svc = await resolve_cp_caller(request, service_key)
    staff_id = "registrar"
    forwarded_identity: str | None = None
    if caller_svc == "registrar":
        pass
    elif caller_svc is not None:
        raise HTTPException(status_code=403, detail="Service not permitted")
    elif identity_header:
        claims = verify_identity_or_raise(identity_header, expected_role={"ops", "risk", "coo"})
        staff_id = claims.sub
        forwarded_identity = identity_header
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


@router.post("/catalog/{name}/review", response_model=CatalogEntryModel)
async def post_catalog_review(
    name: str,
    req: CatalogReviewRequest,
    cp_store: StoreDep,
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
            expected_card_sha=req.card_sha,
            request_id=req.request_id,
            identity_token=id_tok,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CatalogConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/catalog/{name}/second-approval", response_model=CatalogEntryModel)
async def post_catalog_second_approval(
    name: str,
    req: CatalogSecondApprovalRequest,
    cp_store: StoreDep,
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
            expected_card_sha=req.card_sha,
            request_id=req.request_id,
            identity_token=id_tok,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CatalogConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/catalog/{name}/suspend", response_model=CatalogEntryModel)
async def post_catalog_suspend(
    name: str,
    req: CatalogSuspendRequest,
    cp_store: StoreDep,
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


@router.get("/catalog", response_model=CatalogListResponse)
async def get_catalog(
    request: Request,
    cp_store: StoreDep,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> dict[str, Any]:
    caller_svc = await resolve_cp_caller(request, service_key)
    if caller_svc in {"orchestrator", "egress", "records", "auditor", "registrar"}:
        pass
    elif caller_svc is not None:
        raise HTTPException(status_code=403, detail="Service not permitted to list catalog")
    elif identity_header:
        verify_identity_or_raise(identity_header, expected_role={"risk", "coo", "auditor"})
    else:
        raise HTTPException(status_code=401, detail="Authentication required")

    entries = await cp_store.backend.select_rows("catalog", order_by="name")
    return {"agents": entries, "policy_hash": cp_store.policy.policy_hash}


@router.get("/catalog/approved", response_model=CatalogListResponse)
async def get_catalog_approved(
    request: Request,
    cp_store: StoreDep,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> dict[str, Any]:
    caller_svc = await resolve_cp_caller(request, service_key)
    if caller_svc in {"orchestrator", "channel", "egress", "records", "auditor"}:
        pass
    elif caller_svc is not None:
        raise HTTPException(status_code=403, detail="Service not permitted")
    elif identity_header:
        verify_identity_or_raise(identity_header)
    else:
        raise HTTPException(status_code=401, detail="Authentication required")

    entries = await cp_store.backend.select_rows(
        "catalog", where={"status": "approved"}, order_by="name"
    )
    return {"agents": entries, "policy_hash": cp_store.policy.policy_hash}


@router.get("/catalog/revoked-keys", response_model=RevokedKeysResponse)
async def get_revoked_keys(
    request: Request,
    cp_store: StoreDep,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> dict[str, Any]:
    caller_svc = await resolve_cp_caller(request, service_key)
    if caller_svc in {"core", "egress", "model_gateway", "orchestrator", "records", "auditor"}:
        pass
    elif caller_svc is not None:
        raise HTTPException(status_code=403, detail="Service not permitted")
    elif identity_header:
        verify_identity_or_raise(identity_header, expected_role={"risk", "coo"})
    else:
        raise HTTPException(status_code=401, detail="Authentication required")

    rows = await cp_store.backend.select_rows("revoked_keys", order_by="key_hash")
    return {
        "revoked_key_hashes": [str(r["key_hash"]) for r in rows],
        "entries": rows,
    }
