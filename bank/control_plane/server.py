"""FastAPI server factory for the Control Plane (`:8000`, Build Plan §3.2)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from bank.common.http_auth import lazy_app_getattr
from bank.common.store import SqlBackend
from bank.control_plane.routes_approvals import router as approvals_router
from bank.control_plane.routes_catalog import router as catalog_router
from bank.control_plane.routes_queue import router as queue_router
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore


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
            egress_url=os.getenv("FS_EGRESS_URL", "http://localhost:8030"),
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

    app.include_router(catalog_router)
    app.include_router(approvals_router)
    app.include_router(queue_router)
    return app


def __getattr__(name: str) -> Any:
    return lazy_app_getattr(__name__, name, create_control_plane_app)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(create_control_plane_app(), host="0.0.0.0", port=port)
