"""Pooled typed A2A v1.0 JSON-RPC client for internal specialists and Orchestrator (`ADR-012`)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from bank.common.clients.base import ServiceClientError
from bank.common.ids import HEADER_AGENT_KEY, HEADER_SERVICE_KEY
from bank.common.keys import load_agent_keys, load_service_keys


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
        caller_agent: str | None = None,
        caller_service: str | None = None,
        secrets_dir: Path | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._named_clients: dict[str, httpx.AsyncClient] = dict(named_clients or {})
        self._caller_agent = caller_agent
        self._caller_service = caller_service
        self._secrets_dir = secrets_dir
        if http_client is not None:
            self._pool = http_client
            self._owns_pool = False
        else:
            self._pool = httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
            self._owns_pool = True

    async def aclose(self) -> None:
        if self._owns_pool:
            await self._pool.aclose()

    async def request_url(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """Issue an HTTP request using the pooled client without exposing `_pool`."""
        return await self._pool.request(
            method,
            url,
            headers=dict(headers) if headers else None,
            json=dict(json_body) if json_body is not None else None,
        )

    def _caller_auth_headers(self) -> dict[str, str]:
        if self._caller_agent:
            key = str(load_agent_keys(self._secrets_dir)[self._caller_agent]["key"])
            return {HEADER_AGENT_KEY: key}
        if self._caller_service:
            key = load_service_keys(self._secrets_dir)[self._caller_service]
            return {HEADER_SERVICE_KEY: key}
        return {}

    async def send_rpc(
        self,
        *,
        target_name: str,
        target_url: str,
        rpc_body: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
    ) -> A2ARpcEnvelope:
        merged_headers = {
            "A2A-Version": "1.0",
            **self._caller_auth_headers(),
            **dict(headers or {}),
        }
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
