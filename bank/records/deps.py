"""FastAPI dependencies and writer permission matrices for the Records service."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request

from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient, ServiceClientError
from bank.common.http_auth import (
    make_service_dependency,
    resolve_optional_service_caller,
    verify_identity_or_raise,
)
from bank.common.identity import IdentityClaims
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import hash_key_material
from bank.records.store import RecordsStore

EVENT_WRITER_SERVICES: frozenset[str] = frozenset(
    {
        "control_plane",
        "core",
        "orchestrator",
        "egress",
        "channel",
        "registrar",
        "anchor_writer",
    }
)
SERVICE_ALLOWED_EVENT_TYPES: dict[str, frozenset[str]] = {
    "orchestrator": frozenset(
        {
            "request_started",
            "plan_made",
            "agent_called",
            "agent_result",
            "receipt",
            "blocked_attempt",
        }
    ),
    "control_plane": frozenset(
        {
            "policy_decided",
            "approval_requested",
            "consent_given",
            "otp_sent",
            "otp_verified",
            "otp_failed",
            "otp_locked",
            "staff_callback_logged",
            "staff_decision",
            "token_issued",
            "handoff_opened",
            "fraud_case_opened",
            "blocked_attempt",
            "catalog_registered",
            "catalog_baseline_approved",
            "catalog_reviewed",
            "catalog_sent_back",
            "catalog_second_approval",
            "catalog_suspended",
        }
    ),
    "core": frozenset({"receipt", "notice_sent", "blocked_attempt"}),
    "egress": frozenset({"blocked_attempt"}),
    "channel": frozenset({"blocked_attempt"}),
    "registrar": frozenset({"catalog_registered"}),
    "anchor_writer": frozenset({"anchor_written"}),
}
SPECIALIST_CALLER_SERVICES: frozenset[str] = frozenset(
    {"address_change", "mail_hold", "open_account", "close_account"}
)
NOTICE_WRITER_SERVICES: frozenset[str] = frozenset({"control_plane", "core"})
CHAIN_HEAD_READER_SERVICES: frozenset[str] = frozenset({"anchor_writer", "auditor"})
PURGE_CALLER_SERVICES: frozenset[str] = frozenset({"control_plane", "records", "auditor"})


def get_records_store(request: Request) -> RecordsStore:
    store: RecordsStore = request.app.state.store
    return store


def get_records_cp_client(request: Request) -> ControlPlaneClient:
    cp_client: ControlPlaneClient = request.app.state.cp_client
    return cp_client


def get_records_core_client(request: Request) -> CoreClient | None:
    core_client: CoreClient | None = request.app.state.core_client
    return core_client


def get_records_egress_client(request: Request) -> EgressClient | None:
    egress_client: EgressClient | None = request.app.state.egress_client
    return egress_client


async def check_records_service_not_revoked(request: Request, service_key: str) -> None:
    cp_typed = get_records_cp_client(request)
    try:
        revoked = await cp_typed.get_revoked_key_hashes(caller_service="records")
    except ServiceClientError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Revoked-key lookup failed closed: {exc.message}",
        ) from exc
    if hash_key_material(service_key) in revoked:
        raise HTTPException(status_code=403, detail="Service key has been revoked")


def _verify_reader(
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> IdentityClaims:
    return verify_identity_or_raise(identity_header)


async def _verify_audit_viewer(
    request: Request,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> str:
    if service_key:
        caller = await resolve_optional_service_caller(
            request, service_key, revocation_checker=check_records_service_not_revoked
        )
        if caller != "auditor":
            raise HTTPException(status_code=403, detail="Auditor service key required")
        return "service_auditor"
    claims = verify_identity_or_raise(
        identity_header,
        expected_role={"auditor", "risk", "coo"},
        missing_detail="Missing authentication header",
    )
    return claims.role


StoreDep = Annotated[RecordsStore, Depends(get_records_store)]
CpClientDep = Annotated[ControlPlaneClient, Depends(get_records_cp_client)]
CoreClientDep = Annotated[CoreClient | None, Depends(get_records_core_client)]
EgressClientDep = Annotated[EgressClient | None, Depends(get_records_egress_client)]
ServiceCaller = Annotated[
    str, Depends(make_service_dependency(revocation_checker=check_records_service_not_revoked))
]
ReaderClaims = Annotated[IdentityClaims, Depends(_verify_reader)]
AuditViewerRole = Annotated[str, Depends(_verify_audit_viewer)]
