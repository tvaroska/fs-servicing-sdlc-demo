"""FastAPI dependencies and request schemas for the Control Plane."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from bank.common.http_auth import (
    make_role_dependency,
    make_service_dependency,
    resolve_optional_service_caller,
)
from bank.common.identity import IdentityClaims
from bank.common.keys import hash_key_material
from bank.control_plane.store import ControlPlaneStore


def get_cp_store(request: Request) -> ControlPlaneStore:
    store: ControlPlaneStore = request.app.state.store
    return store


async def check_cp_service_not_revoked(request: Request, service_key: str) -> None:
    cp_store = get_cp_store(request)
    if await cp_store.is_key_hash_revoked(hash_key_material(service_key)):
        raise HTTPException(status_code=403, detail="Service key has been revoked")


async def resolve_cp_caller(request: Request, service_key: str | None) -> str | None:
    return await resolve_optional_service_caller(
        request, service_key, revocation_checker=check_cp_service_not_revoked
    )


def _cp_service(allowed: set[str]) -> Any:
    return make_service_dependency(
        allowed_services=allowed, revocation_checker=check_cp_service_not_revoked
    )


StoreDep = Annotated[ControlPlaneStore, Depends(get_cp_store)]
CustomerAuth = Annotated[tuple[IdentityClaims, str], Depends(make_role_dependency({"customer"}))]
RiskAuth = Annotated[tuple[IdentityClaims, str], Depends(make_role_dependency({"risk"}))]
CooAuth = Annotated[tuple[IdentityClaims, str], Depends(make_role_dependency({"coo"}))]
RiskOrCooAuth = Annotated[
    tuple[IdentityClaims, str], Depends(make_role_dependency({"risk", "coo"}))
]
OpsOrRiskOrCooAuth = Annotated[
    tuple[IdentityClaims, str], Depends(make_role_dependency({"ops", "risk", "coo"}))
]

RegistrarService = Annotated[str, Depends(_cp_service({"registrar", "control_plane"}))]
PolicyCallerService = Annotated[str, Depends(_cp_service({"orchestrator", "control_plane"}))]
ApprovalCreatorService = Annotated[str, Depends(_cp_service({"orchestrator"}))]
ChannelCallerService = Annotated[str, Depends(_cp_service({"channel"}))]
HandoffCallerService = Annotated[
    str, Depends(_cp_service({"orchestrator", "channel", "control_plane"}))
]
