"""FastAPI server for the append-only Records service (`:8010`, Build Plan §3.1, Pass E1)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request

from bank.common.canonical import hmac_customer_id
from bank.common.clients import (
    BaseServiceClient,
    ControlPlaneClient,
    CoreClient,
    EgressClient,
    ServiceClientError,
)
from bank.common.events import (
    AgentInboundWrite,
    AgentOutboundWrite,
    AuditEventCreate,
    EventActor,
    ModelCallWrite,
    NoticeWrite,
    OutsideCallWrite,
)
from bank.common.identity import IdentityClaims, IdentityTokenError, verify_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import hash_key_material, load_egress_keys, load_service_keys
from bank.common.store import SqlBackend
from bank.records.auditor import evaluate_audit_bundle
from bank.records.retention import purge_expired_prompts
from bank.records.store import RECORDS_METADATA, RecordsStore

logger = logging.getLogger(__name__)

EVENT_WRITER_SERVICES: frozenset[str] = frozenset(
    {"control_plane", "core", "orchestrator", "egress", "channel", "registrar"}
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
    "records": frozenset({"anchor_written", "notice_sent"}),
}
SPECIALIST_CALLER_SERVICES: frozenset[str] = frozenset(
    {"address_change", "mail_hold", "open_account", "close_account"}
)
NOTICE_WRITER_SERVICES: frozenset[str] = frozenset({"control_plane", "core"})
ANCHOR_CALLER_SERVICES: frozenset[str] = frozenset(
    {"control_plane", "orchestrator", "auditor", "records"}
)
PURGE_CALLER_SERVICES: frozenset[str] = frozenset({"control_plane", "records", "auditor"})


class _VendorReconciliationClient(BaseServiceClient):
    service_name = "card_vendor"
    default_url = "http://localhost:8401"
    env_var = "FS_CARD_VENDOR_URL"


async def _check_service_key_not_revoked(
    request: Request,
    service_key: str,
) -> None:
    cp_typed: ControlPlaneClient | None = getattr(request.app.state, "cp_client", None)
    if cp_typed is None:
        return
    try:
        revoked = await cp_typed.get_revoked_key_hashes(caller_service="records")
    except ServiceClientError:
        return
    if hash_key_material(service_key) in revoked:
        raise HTTPException(status_code=403, detail="Service key has been revoked")


async def _verify_service_caller(
    request: Request,
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> str:
    if not service_key:
        raise HTTPException(status_code=401, detail="Missing x-fs-service-key header")
    known = load_service_keys()
    for svc_name, expected_key in known.items():
        if secrets.compare_digest(service_key, expected_key):
            await _check_service_key_not_revoked(request, service_key)
            return svc_name
    raise HTTPException(status_code=403, detail="Invalid service key")


def _verify_staff_or_customer_reader(
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> IdentityClaims:
    if not identity_header:
        raise HTTPException(status_code=401, detail="Missing x-fs-identity header")
    try:
        return verify_identity_token(identity_header)
    except IdentityTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


async def _verify_audit_viewer_role(
    request: Request,
    identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> str:
    if service_key:
        known = load_service_keys()
        auditor_key = known.get("auditor")
        if auditor_key and secrets.compare_digest(service_key, auditor_key):
            await _check_service_key_not_revoked(request, service_key)
            return "service_auditor"
        raise HTTPException(status_code=403, detail="Auditor service key required")
    if not identity_header:
        raise HTTPException(status_code=401, detail="Missing authentication header")
    try:
        claims = verify_identity_token(identity_header)
    except IdentityTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if claims.role not in {"auditor", "risk", "coo"}:
        raise HTTPException(
            status_code=403,
            detail="Auditor, Risk, or COO role required",
        )
    return claims.role


ServiceCaller = Annotated[str, Depends(_verify_service_caller)]
ReaderClaims = Annotated[IdentityClaims, Depends(_verify_staff_or_customer_reader)]
AuditViewerRole = Annotated[str, Depends(_verify_audit_viewer_role)]


def create_records_app(
    store: RecordsStore | None = None,
    *,
    database_url: str | None = None,
    anchor_path: Path | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    egress_client: EgressClient | httpx.AsyncClient | None = None,
    egress_url: str | None = None,
    vendor_client: httpx.AsyncClient | None = None,
    vendor_url: str | None = None,
) -> FastAPI:
    """Create the append-only Records FastAPI application (`zero PUT/PATCH/DELETE routes`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_RECORDS_DB_URL")
        backend = SqlBackend(RECORDS_METADATA, db_url) if db_url else None
        records_store = RecordsStore(backend=backend, anchor_path=anchor_path)
    else:
        records_store = store

    has_cp_source = bool(
        control_plane_client is not None
        or control_plane_url
        or os.getenv("FS_CONTROL_PLANE_URL")
    )
    has_core_source = bool(
        core_client is not None or core_url or os.getenv("FS_CORE_URL")
    )
    has_egress_source = bool(
        egress_client is not None or egress_url or os.getenv("FS_EGRESS_URL")
    )
    has_vendor_source = bool(
        vendor_client is not None or vendor_url or os.getenv("FS_CARD_VENDOR_URL")
    )

    cp_typed: ControlPlaneClient | None = (
        ControlPlaneClient.coerce(
            control_plane_client,
            base_url=control_plane_url,
            caller_service="records",
        )
        if has_cp_source
        else None
    )
    core_typed: CoreClient | None = (
        CoreClient.coerce(
            core_client,
            base_url=core_url,
            caller_agent="auditor",
        )
        if has_core_source
        else None
    )
    egress_typed: EgressClient | None = (
        EgressClient.coerce(
            egress_client,
            base_url=egress_url,
            caller_agent="records",
        )
        if has_egress_source
        else None
    )
    vendor_typed: _VendorReconciliationClient | None = (
        _VendorReconciliationClient(http_client=vendor_client, base_url=vendor_url)
        if has_vendor_source
        else None
    )

    if records_store._version_provider is None and cp_typed is not None:
        version_cache: dict[str, Any] = {"expires_at": 0.0, "stamps": {}}

        async def _http_catalog_version_provider() -> dict[str, Any]:
            now = time.monotonic()
            if now < float(version_cache["expires_at"]) and version_cache["stamps"]:
                return dict(version_cache["stamps"])
            agent_cards: dict[str, str] = {}
            image_digests: dict[str, str] = {}
            try:
                rows = await cp_typed.list_catalog(caller_service="records")
                for row in rows:
                    if row.status == "approved":
                        if row.name and row.card_sha:
                            agent_cards[row.name] = row.card_sha
                        if row.name and row.image_digest:
                            image_digests[row.name] = row.image_digest
            except ServiceClientError:
                pass
            stamps = {
                "agent_cards": agent_cards,
                "image_digests": image_digests,
            }
            version_cache["stamps"] = stamps
            version_cache["expires_at"] = now + 2.0
            return stamps

        records_store.set_version_provider(_http_catalog_version_provider)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await records_store.initialize()
        await records_store.write_anchor()
        interval_sec = max(1, int(os.getenv("FS_ANCHOR_INTERVAL_SECONDS", "3600")))

        async def _anchor_schedule_loop() -> None:
            while True:
                await asyncio.sleep(interval_sec)
                with contextlib.suppress(Exception):
                    await records_store.write_anchor()

        anchor_task = asyncio.create_task(_anchor_schedule_loop())
        try:
            yield
        finally:
            anchor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await anchor_task
            if cp_typed is not None:
                await cp_typed.aclose()
            if core_typed is not None:
                await core_typed.aclose()
            if egress_typed is not None:
                await egress_typed.aclose()
            if vendor_typed is not None:
                await vendor_typed.aclose()
            await records_store.close()

    app = FastAPI(
        title="Springfield Savings — Records Service",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.store = records_store
    app.state.cp_client = cp_typed
    if not os.getenv("FS_RECORDS_URL"):
        from model_gateway.records_logger import records_logger_callback

        records_logger_callback.records_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://records"
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "records"}

    @app.post("/events")
    async def post_event(
        payload: AuditEventCreate,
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
            try:
                id_claims = verify_identity_token(identity_header)
            except IdentityTokenError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            actor_kind = "customer" if id_claims.role == "customer" else "staff"
            bound_actor = EventActor(kind=actor_kind, id=id_claims.sub)  # type: ignore[arg-type]
        else:
            bound_actor = EventActor(kind="service", id=caller)

        try:
            return await records_store.append_event(payload, bound_actor=bound_actor)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/model-calls")
    async def post_model_call(
        payload: ModelCallWrite,
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        if caller != "model_gateway":
            raise HTTPException(
                status_code=403,
                detail="Only model_gateway may write to /model-calls",
            )
        return await records_store.log_model_call(payload.model_dump(mode="json"))

    @app.post("/outside-calls")
    async def post_outside_call(
        payload: OutsideCallWrite,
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

    @app.post("/agent-outbound")
    async def post_agent_outbound(
        payload: AgentOutboundWrite,
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        if caller != "orchestrator":
            raise HTTPException(
                status_code=403,
                detail="Only orchestrator may write to /agent-outbound",
            )
        return await records_store.log_agent_outbound(payload.model_dump(mode="json"))

    @app.post("/agent-inbound")
    async def post_agent_inbound(
        payload: AgentInboundWrite,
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

    @app.post("/notices")
    async def post_notice(
        payload: NoticeWrite,
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        if caller not in NOTICE_WRITER_SERVICES:
            raise HTTPException(
                status_code=403,
                detail=f"Service {caller!r} is not permitted to write notices",
            )
        logger.info("Recording notice for customer=%s", hmac_customer_id(payload.customer_id))
        return await records_store.add_notice(payload.model_dump(mode="json", exclude_none=True))

    @app.get("/requests/{request_id}")
    async def get_request_timeline(
        request_id: str,
        claims: ReaderClaims,
    ) -> dict[str, Any]:
        if claims.role == "customer":
            raise HTTPException(
                status_code=403,
                detail="Staff role required to read request audit timelines",
            )
        return await records_store.get_request_timeline(request_id, viewer_role=claims.role)

    @app.get("/verify")
    async def verify_ledger() -> dict[str, Any]:
        return await records_store.verify_all()

    @app.get("/audit-export")
    async def get_audit_export(
        viewer_role: AuditViewerRole,
    ) -> dict[str, Any]:
        return await records_store.export_all(viewer_role=viewer_role)

    @app.get("/auditor-check")
    async def get_auditor_check(
        viewer_role: AuditViewerRole,
    ) -> dict[str, Any]:
        export_data = await records_store.export_all(viewer_role=viewer_role)

        catalog_entries: list[dict[str, Any]] | None = None
        if cp_typed is not None:
            try:
                cat_models = await cp_typed.list_catalog(caller_service="records")
                catalog_entries = [m.model_dump(mode="json") for m in cat_models]
            except ServiceClientError:
                catalog_entries = None

        core_receipts: list[dict[str, Any]] | None = None
        if core_typed is not None:
            try:
                core_receipts = await core_typed.get_reconciliation_receipts(
                    agent_name="auditor"
                )
            except (ServiceClientError, KeyError, FileNotFoundError):
                core_receipts = None

        vendor_recon: dict[str, Any] | None = None
        if egress_typed is not None:
            try:
                vendor_recon = await egress_typed.get_vendor_reconciliation(
                    "card_services", caller_agent="records"
                )
            except (ServiceClientError, ValueError, FileNotFoundError, KeyError):
                vendor_recon = None
        elif vendor_typed is not None:
            try:
                cred = load_egress_keys().get("card_vendor_credential", "")
                v_resp = await vendor_typed.request_raw(
                    "GET",
                    "/reconciliation",
                    headers={"Authorization": f"Bearer {cred}"},
                )
                raw_vr = v_resp.json()
                if isinstance(raw_vr, dict):
                    vendor_recon = raw_vr
            except (ServiceClientError, ValueError, FileNotFoundError):
                vendor_recon = None

        return evaluate_audit_bundle(
            export_data,
            anchor_path=records_store._anchor_path,
            public_key_pem=records_store._public_key_pem,
            catalog_entries=catalog_entries,
            core_receipts=core_receipts,
            vendor_reconciliation=vendor_recon,
            now=records_store.now_utc(),
        )

    @app.post("/anchor")
    async def post_anchor(
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        if caller not in ANCHOR_CALLER_SERVICES:
            raise HTTPException(
                status_code=403,
                detail=f"Service {caller!r} is not permitted to write anchors",
            )
        return await records_store.write_anchor()

    @app.get("/notices")
    async def get_notices(
        claims: ReaderClaims,
        customer: str | None = Query(default=None),
    ) -> dict[str, Any]:
        target_customer = customer
        for_staff = claims.role != "customer"
        if claims.role == "customer":
            if target_customer and target_customer != claims.sub:
                raise HTTPException(
                    status_code=403, detail="Cannot view another customer's notices"
                )
            target_customer = claims.sub
        notices = await records_store.list_notices(
            customer_id=target_customer,
            for_staff=for_staff,
        )
        return {"notices": notices}

    @app.post("/retention/purge")
    async def post_retention_purge(
        caller: ServiceCaller,
    ) -> dict[str, int]:
        if caller not in PURGE_CALLER_SERVICES:
            raise HTTPException(
                status_code=403,
                detail=f"Service {caller!r} is not permitted to purge prompts",
            )
        purged = await purge_expired_prompts(records_store)
        return {"purged_model_calls": purged}

    return app


app = create_records_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8010"))
    uvicorn.run(create_records_app(), host="0.0.0.0", port=port)
