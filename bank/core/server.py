"""FastAPI server factory for simulated Core Banking (`:8020`, Build Plan §3.3)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from bank.common.http_auth import lazy_app_getattr
from bank.common.store import SqlBackend
from bank.core.routes_accounts import router as accounts_router
from bank.core.routes_customers import router as customers_router
from bank.core.store import CORE_METADATA, CoreStore


def create_core_app(
    store: CoreStore | None = None,
    *,
    database_url: str | None = None,
) -> FastAPI:
    """Create the simulated Core Banking FastAPI application (`:8020`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_CORE_DB_URL")
        backend = SqlBackend(CORE_METADATA, db_url) if db_url else None
        core_store = CoreStore(
            backend=backend,
            records_url=os.getenv("FS_RECORDS_URL", "http://localhost:8010"),
            control_plane_url=os.getenv("FS_CONTROL_PLANE_URL", "http://localhost:8000"),
        )
    else:
        core_store = store

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await core_store.initialize(seed=True)
        yield
        await core_store.close()

    app = FastAPI(title="Springfield Savings — Core Banking", version="1.0.0", lifespan=lifespan)
    app.state.store = core_store

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "core"}

    app.include_router(customers_router)
    app.include_router(accounts_router)
    return app


def __getattr__(name: str) -> Any:
    return lazy_app_getattr(__name__, name, create_core_app)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8020"))
    uvicorn.run(create_core_app(), host="0.0.0.0", port=port)
