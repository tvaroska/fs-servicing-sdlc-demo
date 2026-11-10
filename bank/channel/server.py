"""FastAPI server factory for the Channel Service (`:8300`, Build Plan §3.6)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.orchestrator_client import OrchestratorClient
from bank.channel.routes_conversations import router as conversations_router
from bank.channel.routes_views_and_proxy import router as views_router
from bank.common.clients import ControlPlaneClient, RecordsClient
from bank.common.http_auth import lazy_app_getattr
from bank.common.store import SqlBackend


def create_channel_app(
    store: ConversationStore | None = None,
    *,
    database_url: str | None = None,
    orchestrator_client: OrchestratorClient | None = None,
    orchestrator_http_client: httpx.AsyncClient | None = None,
    orchestrator_url: str | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
) -> FastAPI:
    """Create the Channel Service FastAPI application (`:8300`)."""
    if store is None:
        db_url = database_url or os.getenv("FS_CHANNEL_DB_URL")
        backend = SqlBackend(CHANNEL_METADATA, db_url) if db_url else None
        conv_store = ConversationStore(backend=backend)
    else:
        conv_store = store

    orch_client = orchestrator_client or OrchestratorClient(
        http_client=orchestrator_http_client, orchestrator_url=orchestrator_url
    )
    cp_typed = ControlPlaneClient.coerce(
        control_plane_client, base_url=control_plane_url, caller_service="channel"
    )
    rec_typed = RecordsClient.coerce(records_client, base_url=records_url, caller_service="channel")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await conv_store.initialize()
        yield
        await orch_client.aclose()
        await cp_typed.aclose()
        await rec_typed.aclose()
        await conv_store.close()

    app = FastAPI(title="Springfield Savings — Channel Service", version="1.0.0", lifespan=lifespan)
    app.state.store = conv_store
    app.state.orchestrator_client = orch_client
    app.state.cp_client = cp_typed
    app.state.records_client = rec_typed

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "channel"}

    app.include_router(conversations_router)
    app.include_router(views_router)
    return app


def __getattr__(name: str) -> Any:
    return lazy_app_getattr(__name__, name, create_channel_app)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8300"))
    uvicorn.run(create_channel_app(), host="0.0.0.0", port=port)
