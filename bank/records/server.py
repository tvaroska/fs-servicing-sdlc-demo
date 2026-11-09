"""FastAPI server for the append-only Records service (`:8010`, Build Plan §3.1)."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query

from bank.common.canonical import hmac_customer_id
from bank.common.identity import IdentityClaims, IdentityTokenError, verify_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys
from bank.common.store import SqlBackend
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
) -> FastAPI:
    """Create the append-only Records FastAPI application (`zero PUT/PATCH/DELETE routes`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_RECORDS_DB_URL")
        backend = SqlBackend(RECORDS_METADATA, db_url) if db_url else None
        records_store = RecordsStore(backend=backend, anchor_path=anchor_path)
    else:
        records_store = store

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

