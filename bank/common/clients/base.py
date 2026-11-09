"""Shared pooled `httpx.AsyncClient` base wrapper raising on non-2xx (`ADR-012`)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

ModelT = TypeVar("ModelT", bound=BaseModel)


class ServiceClientError(RuntimeError):
    """Raised when an upstream HTTP service returns non-2xx, invalid JSON, or fails transport."""

    def __init__(
        self,
        service: str,
        message: str,
        *,
        status_code: int | None = None,
        code: str = "service_http_error",
        body: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.service = service
        self.status_code = status_code
        self.code = code
        self.message = message
        self.body: dict[str, Any] = dict(body or {})


class BaseServiceClient:
    """Pooled async HTTP client for a single bank service."""

    service_name: str = "service"
    default_url: str = "http://localhost:8000"
    env_var: str = ""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        resolved_url = (
            base_url
            or (os.getenv(self.env_var) if self.env_var else None)
            or self.default_url
        ).rstrip("/")
        self.base_url = resolved_url
        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=resolved_url,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
            self._owns_client = True

    @property
    def http_client(self) -> httpx.AsyncClient:
        return self._client

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def request_raw(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        allow_non_2xx: bool = False,
    ) -> httpx.Response:
        try:
            resp = await self._client.request(
                method,
                path,
                headers=dict(headers) if headers else None,
                params=dict(params) if params else None,
                json=json_body,
                content=content,
            )
        except httpx.HTTPError as exc:
            raise ServiceClientError(
                self.service_name,
                f"{self.service_name} {method} {path} transport error: {exc}",
                status_code=None,
                code=f"{self.service_name}_unreachable",
            ) from exc

        if not allow_non_2xx and (resp.status_code < 200 or resp.status_code >= 300):
            parsed: dict[str, Any] = {}
            try:
                raw = resp.json()
                if isinstance(raw, dict):
                    parsed = raw
            except ValueError:
                parsed = {}
            err_code = str(
                parsed.get("code")
                or (parsed.get("error") or {}).get("code")
                or f"{self.service_name}_http_{resp.status_code}"
            )
            err_msg = str(
                parsed.get("message")
                or parsed.get("detail")
                or (parsed.get("error") or {}).get("message")
                or f"{self.service_name} {method} {path} returned HTTP {resp.status_code}"
            )
            raise ServiceClientError(
                self.service_name,
                err_msg,
                status_code=resp.status_code,
                code=err_code,
                body=parsed,
            )
        return resp

    async def request_model(
        self,
        method: str,
        path: str,
        model_cls: type[ModelT],
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
    ) -> ModelT:
        resp = await self.request_raw(
            method,
            path,
            headers=headers,
            params=params,
            json_body=json_body,
        )
        try:
            payload = resp.json()
            return model_cls.model_validate(payload)
        except (ValueError, ValidationError) as exc:
            raise ServiceClientError(
                self.service_name,
                f"{self.service_name} {method} {path} returned invalid schema: {exc}",
                status_code=resp.status_code,
                code=f"{self.service_name}_invalid_schema",
            ) from exc
