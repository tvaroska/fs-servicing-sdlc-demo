"""FastAPI server factory for the append-only Records service (`:8010`, Build Plan §3.1)."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient
from bank.common.http_auth import lazy_app_getattr
from bank.common.store import SqlBackend
from bank.records.routes_reads import router as reads_router
from bank.records.routes_writes import router as writes_router
from bank.records.store import RECORDS_METADATA, RecordsStore


def _attach_catalog_version_provider(
    records_store: RecordsStore,
    cp_typed: ControlPlaneClient,
) -> None:
    if records_store.has_version_provider:
        return
    version_cache: dict[str, Any] = {"expires_at": 0.0, "stamps": {}}

    async def _provider() -> dict[str, Any]:
        now = time.monotonic()
        if now < float(version_cache["expires_at"]) and version_cache["stamps"]:
            return dict(version_cache["stamps"])
        catalog_resp = await cp_typed.list_catalog_response(caller_service="records")
        rows = catalog_resp.agents
        stamps: dict[str, Any] = {
            "agent_cards": {r.name: r.card_sha for r in rows if r.status == "approved" and r.name},
            "image_digests": {
                r.name: r.image_digest for r in rows if r.status == "approved" and r.name
            },
        }
        if catalog_resp.policy_hash:
            stamps["policy_hash"] = catalog_resp.policy_hash
        version_cache["stamps"] = stamps
        version_cache["expires_at"] = now + 2.0
        return stamps

    records_store.set_version_provider(_provider)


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
) -> FastAPI:
    """Create the append-only Records FastAPI application (`zero PUT/PATCH/DELETE routes`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_RECORDS_DB_URL")
        backend = SqlBackend(RECORDS_METADATA, db_url) if db_url else None
        records_store = RecordsStore(backend=backend, anchor_path=anchor_path)
    else:
        records_store = store

    resolved_cp_url = (control_plane_url or os.getenv("FS_CONTROL_PLANE_URL") or "").strip()
    if control_plane_client is None and not resolved_cp_url:
        msg = (
            "Records service requires control_plane_client or FS_CONTROL_PLANE_URL "
            "at startup (fail-closed service-key revocation)."
        )
        raise RuntimeError(msg)

    cp_typed = ControlPlaneClient.coerce(
        control_plane_client, base_url=resolved_cp_url or None, caller_service="records"
    )
    core_typed = (
        CoreClient.coerce(core_client, base_url=core_url, caller_agent="auditor")
        if (core_client is not None or core_url or os.getenv("FS_CORE_URL"))
        else None
    )
    egress_typed = (
        EgressClient.coerce(egress_client, base_url=egress_url, caller_agent="records")
        if (egress_client is not None or egress_url or os.getenv("FS_EGRESS_URL"))
        else None
    )
    _attach_catalog_version_provider(records_store, cp_typed)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await records_store.initialize()
        try:
            yield
        finally:
            await cp_typed.aclose()
            if core_typed is not None:
                await core_typed.aclose()
            if egress_typed is not None:
                await egress_typed.aclose()
            await records_store.close()

    app = FastAPI(title="Springfield Savings — Records Service", version="1.0.0", lifespan=lifespan)
    app.state.store = records_store
    app.state.cp_client = cp_typed
    app.state.core_client = core_typed
    app.state.egress_client = egress_typed

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "records"}

    app.include_router(writes_router)
    app.include_router(reads_router)
    return app


def __getattr__(name: str) -> Any:
    return lazy_app_getattr(__name__, name, create_records_app)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8010"))
    uvicorn.run(create_records_app(), host="0.0.0.0", port=port)
