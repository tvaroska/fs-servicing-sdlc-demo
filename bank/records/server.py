"""FastAPI server for the append-only Records service (`:8010`, Build Plan §3.1)."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query

from bank.common.canonical import hmac_customer_id
from bank.common.identity import IdentityClaims, IdentityTokenError, verify_identity_token
from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import load_agent_keys, load_egress_keys, load_service_keys
from bank.common.store import SqlBackend
from bank.records.auditor import evaluate_audit_bundle
from bank.records.retention import DEFAULT_PROMPT_RETENTION_DAYS, purge_expired_prompts
from bank.records.store import RECORDS_METADATA, AuditEventCreate, RecordsStore

logger = logging.getLogger(__name__)


def _verify_service_caller(
    service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
) -> str:
    if not service_key:
        raise HTTPException(status_code=401, detail="Missing x-fs-service-key header")
    known = load_service_keys()
    for svc_name, expected_key in known.items():
        if service_key == expected_key:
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


ServiceCaller = Annotated[str, Depends(_verify_service_caller)]
ReaderClaims = Annotated[IdentityClaims, Depends(_verify_staff_or_customer_reader)]


def create_records_app(
    store: RecordsStore | None = None,
    *,
    database_url: str | None = None,
    anchor_path: Path | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
    core_client: httpx.AsyncClient | None = None,
    core_url: str | None = None,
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

    if records_store._version_provider is None:
        version_cache: dict[str, Any] = {"expires_at": 0.0, "stamps": {}}

        async def _http_catalog_version_provider() -> dict[str, Any]:
            now = time.monotonic()
            if now < float(version_cache["expires_at"]) and version_cache["stamps"]:
                return dict(version_cache["stamps"])
            cp_base = control_plane_url or os.getenv("FS_CONTROL_PLANE_URL")
            agent_cards: dict[str, str] = {}
            image_digests: dict[str, str] = {}
            try:
                rows: list[dict[str, Any]] = []
                if control_plane_client is not None:
                    resp = await control_plane_client.get("/catalog")
                    if resp.status_code == 200:
                        rows = list(resp.json().get("agents") or [])
                elif cp_base:
                    async with httpx.AsyncClient(base_url=cp_base, timeout=2.0) as client:
                        resp = await client.get("/catalog")
                        if resp.status_code == 200:
                            rows = list(resp.json().get("agents") or [])
                for row in rows:
                    if row.get("status") == "approved":
                        name = str(row.get("name") or "")
                        if name and row.get("card_sha"):
                            agent_cards[name] = str(row["card_sha"])
                        if name and row.get("image_digest"):
                            image_digests[name] = str(row["image_digest"])
            except httpx.HTTPError:
                pass
            stamps = {
                "model_alias": os.getenv("FS_MODEL", "fs-default"),
                "model_upstream": os.getenv("FS_MODEL_UPSTREAM", "vertex_ai/gemini-3.8-flash"),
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
        yield
        await records_store.close()

    app = FastAPI(
        title="Springfield Savings — Records Service",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.store = records_store

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "records"}

    @app.post("/events")
    async def post_event(
        payload: AuditEventCreate,
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        del caller
        try:
            return await records_store.append_event(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/model-calls")
    async def post_model_call(
        payload: dict[str, Any],
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        del caller
        return await records_store.log_model_call(payload)

    @app.post("/outside-calls")
    async def post_outside_call(
        payload: dict[str, Any],
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        del caller
        try:
            return await records_store.log_outside_call(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/agent-outbound")
    async def post_agent_outbound(
        payload: dict[str, Any],
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        del caller
        return await records_store.log_agent_outbound(payload)

    @app.post("/agent-inbound")
    async def post_agent_inbound(
        payload: dict[str, Any],
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        del caller
        return await records_store.log_agent_inbound(payload)

    @app.post("/notices")
    async def post_notice(
        payload: dict[str, Any],
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        del caller
        cust_id = str(payload.get("customer_id") or "")
        logger.info("Recording notice for customer=%s", hmac_customer_id(cust_id))
        return await records_store.add_notice(payload)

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
        claims: ReaderClaims,
    ) -> dict[str, Any]:
        if claims.role not in {"auditor", "risk", "coo"}:
            raise HTTPException(
                status_code=403,
                detail="Auditor, Risk, or COO role required for audit export",
            )
        return await records_store.export_all()

    @app.get("/auditor-check")
    async def get_auditor_check(
        claims: ReaderClaims,
    ) -> dict[str, Any]:
        if claims.role not in {"auditor", "risk", "coo"}:
            raise HTTPException(
                status_code=403,
                detail="Auditor, Risk, or COO role required for auditor check",
            )
        export_data = await records_store.export_all()

        catalog_entries: list[dict[str, Any]] | None = None
        cp_base = control_plane_url or os.getenv("FS_CONTROL_PLANE_URL")
        try:
            if control_plane_client is not None:
                cp_resp = await control_plane_client.get("/catalog")
                if cp_resp.status_code == 200:
                    catalog_entries = list(cp_resp.json().get("agents") or [])
            elif cp_base:
                async with httpx.AsyncClient(base_url=cp_base, timeout=3.0) as client:
                    cp_resp = await client.get("/catalog")
                    if cp_resp.status_code == 200:
                        catalog_entries = list(cp_resp.json().get("agents") or [])
        except httpx.HTTPError:
            catalog_entries = None

        core_receipts: list[dict[str, Any]] | None = None
        core_base = core_url or os.getenv("FS_CORE_URL")
        try:
            agent_keys = load_agent_keys()
            rec_key = (agent_keys.get("auditor") or agent_keys["orchestrator"])["key"]
            hdrs = {HEADER_AGENT_KEY: str(rec_key)}
            if core_client is not None:
                c_resp = await core_client.get("/reconciliation/receipts", headers=hdrs)
                if c_resp.status_code == 200:
                    core_receipts = list(c_resp.json().get("receipts") or [])
            elif core_base:
                async with httpx.AsyncClient(base_url=core_base, timeout=3.0) as client:
                    c_resp = await client.get("/reconciliation/receipts", headers=hdrs)
                    if c_resp.status_code == 200:
                        core_receipts = list(c_resp.json().get("receipts") or [])
        except (httpx.HTTPError, KeyError, FileNotFoundError):
            core_receipts = None

        vendor_recon: dict[str, Any] | None = None
        v_base = vendor_url or os.getenv("FS_CARD_VENDOR_URL")
        try:
            cred = load_egress_keys().get("card_vendor_credential", "")
            vhdrs = {"Authorization": f"Bearer {cred}"}
            if vendor_client is not None:
                v_resp = await vendor_client.get("/reconciliation", headers=vhdrs)
                if v_resp.status_code == 200:
                    vendor_recon = v_resp.json()
            elif v_base:
                async with httpx.AsyncClient(base_url=v_base, timeout=2.0) as client:
                    v_resp = await client.get("/reconciliation", headers=vhdrs)
                    if v_resp.status_code == 200:
                        vendor_recon = v_resp.json()
        except (httpx.HTTPError, FileNotFoundError):
            vendor_recon = None

        return evaluate_audit_bundle(
            export_data,
            anchor_path=records_store._anchor_path,
            public_key_pem=records_store._public_key_pem,
            catalog_entries=catalog_entries,
            core_receipts=core_receipts,
            vendor_reconciliation=vendor_recon,
        )

    @app.post("/anchor")
    async def post_anchor(
        caller: ServiceCaller,
    ) -> dict[str, Any]:
        del caller
        return await records_store.write_anchor()

    @app.get("/notices")
    async def get_notices(
        claims: ReaderClaims,
        customer: str | None = Query(default=None),
    ) -> dict[str, Any]:
        target_customer = customer
        if claims.role == "customer":
            if target_customer and target_customer != claims.sub:
                raise HTTPException(
                    status_code=403, detail="Cannot view another customer's notices"
                )
            target_customer = claims.sub
        notices = await records_store.list_notices(customer_id=target_customer)
        return {"notices": notices}

    @app.post("/retention/purge")
    async def post_retention_purge(
        caller: ServiceCaller,
        retention_days: int = Query(default=DEFAULT_PROMPT_RETENTION_DAYS, ge=1),
    ) -> dict[str, int]:
        del caller
        purged = await purge_expired_prompts(records_store, retention_days=retention_days)
        return {"purged_model_calls": purged}

    return app


app = create_records_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8010"))
    uvicorn.run(create_records_app(), host="0.0.0.0", port=port)

