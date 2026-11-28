"""FastAPI server factory for the Egress Guard (`:8030`, Build Plan §3.7)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from bank.common.clients import ControlPlaneClient, CoreClient, RecordsClient
from bank.common.http_auth import lazy_app_getattr
from bank.common.keys import require_service_keys_present
from bank.common.store import StorageBackend
from bank.egress.context import EgressContext
from bank.egress.routes_external import router as external_router
from bank.egress.routes_vendor import router as vendor_router


def create_egress_app(
    *,
    control_plane_url: str | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    vendor_clients: Mapping[str, httpx.AsyncClient] | None = None,
    vendor_urls: Mapping[str, str] | None = None,
    usps_client: httpx.AsyncClient | None = None,
    phone_simulator_client: httpx.AsyncClient | None = None,
    phone_simulator_url: str | None = None,
    config_path: Path | None = None,
    secrets_dir: Path | None = None,
    backend: StorageBackend | None = None,
) -> FastAPI:
    """Create the Egress Guard FastAPI application (`:8030`)."""
    ctx = EgressContext(
        control_plane_url=control_plane_url,
        control_plane_client=control_plane_client,
        records_url=records_url,
        records_client=records_client,
        core_url=core_url,
        core_client=core_client,
        vendor_clients=vendor_clients,
        vendor_urls=vendor_urls,
        usps_client=usps_client,
        phone_simulator_client=phone_simulator_client,
        phone_simulator_url=phone_simulator_url,
        config_path=config_path,
        secrets_dir=secrets_dir,
        backend=backend,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        require_service_keys_present(
            secrets_dir=secrets_dir, need_service_keys=True, need_egress_keys=True
        )
        await ctx.initialize()
        yield
        await ctx.aclose()

    app = FastAPI(title="Springfield Savings — Egress Guard", version="1.0.0", lifespan=lifespan)
    app.state.ctx = ctx

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "egress"}

    app.include_router(vendor_router)
    app.include_router(external_router)
    return app


def __getattr__(name: str) -> Any:
    return lazy_app_getattr(__name__, name, create_egress_app)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8030"))
    uvicorn.run(create_egress_app(), host="0.0.0.0", port=port)
