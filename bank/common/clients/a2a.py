"""Pooled typed A2A v1.0 JSON-RPC client for internal specialists and Orchestrator (`ADR-012`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx
from pydantic import BaseModel

from bank.common.clients.base import ServiceClientError


class A2ARpcEnvelope(BaseModel):
    jsonrpc: str = "2.0"
    id: str | int | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class A2AClient:
    """Shared pooled `httpx.AsyncClient` for A2A v1.0 `SendMessage` calls."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        named_clients: Mapping[str, httpx.AsyncClient] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._named_clients: dict[str, httpx.AsyncClient] = dict(named_clients or {})
        if http_client is not None:
            self._pool = http_client
            self._owns_pool = False
        else:
            self._pool = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
            self._owns_pool = True

    async def aclose(self) -> None:
        if self._owns_pool:
            await self._pool.aclose()

    async def send_rpc(
        self,
        *,
        target_name: str,
        target_url: str,
        rpc_body: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
    ) -> A2ARpcEnvelope:
        merged_headers = {"A2A-Version": "1.0", **dict(headers or {})}
        override = self._named_clients.get(target_name)
        try:
            if override is not None:
                resp = await override.post("/", json=dict(rpc_body), headers=merged_headers)
            else:
                url = target_url.rstrip("/") + "/"
                resp = await self._pool.post(url, json=dict(rpc_body), headers=merged_headers)
        except httpx.HTTPError as exc:
            raise ServiceClientError(
                target_name,
                f"A2A call to {target_name} failed: {exc}",
                status_code=None,
                code="specialist_unreachable",
            ) from exc

        if resp.status_code < 200 or resp.status_code >= 300:
            raise ServiceClientError(
                target_name,
                f"A2A call to {target_name} returned HTTP {resp.status_code}",
                status_code=resp.status_code,
                code="specialist_http_error",
            )
        try:
            return A2ARpcEnvelope.model_validate(resp.json())
        except Exception as exc:
            raise ServiceClientError(
                target_name,
                f"A2A call to {target_name} returned invalid JSON-RPC payload: {exc}",
                status_code=resp.status_code,
                code="specialist_invalid_jsonrpc",
            ) from exc
