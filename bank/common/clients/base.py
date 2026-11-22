"""Shared pooled `httpx.AsyncClient` base wrapper raising on non-2xx (`ADR-012`)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Self, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    HEADER_SERVICE_KEY,
)
from bank.common.keys import (
    get_secrets_dir,
    load_agent_keys,
    load_egress_keys,
    load_service_keys,
)

ModelT = TypeVar("ModelT", bound=BaseModel)
KeyKind = Literal["service", "agent", "egress"]

_AUTH_HEADER_BY_KIND: dict[KeyKind, str] = {
    "service": HEADER_SERVICE_KEY,
    "agent": HEADER_AGENT_KEY,
    "egress": HEADER_EGRESS_KEY,
}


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
    """Pooled async HTTP client for a single bank service with cached caller keys."""

    service_name: str = "service"
    default_url: str = "http://localhost:8000"
    env_var: str = ""
    default_timeout: float = 10.0
    key_kind: KeyKind = "service"
    require_caller: bool = False

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        caller: str | None = None,
        caller_service: str | None = None,
        caller_agent: str | None = None,
        secrets_dir: Path | None = None,
        timeout: float | None = None,
    ) -> None:
        resolved_url = (
            base_url or (os.getenv(self.env_var) if self.env_var else None) or self.default_url
        ).rstrip("/")
        self.base_url = resolved_url
        self.caller: str | None = caller or caller_service or caller_agent
        self.secrets_dir: Path | None = secrets_dir
        self._key_cache: dict[tuple[Path, str], str] = {}
        eff_timeout = timeout if timeout is not None else self.default_timeout
        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=resolved_url,
                timeout=eff_timeout,
                follow_redirects=False,
                trust_env=False,
            )
            self._owns_client = True

    @property
    def caller_service(self) -> str | None:
        return self.caller

    @property
    def caller_agent(self) -> str | None:
        return self.caller

    @property
    def http_client(self) -> httpx.AsyncClient:
        return self._client

    @classmethod
    def coerce(
        cls,
        client: Self | httpx.AsyncClient | None,
        *,
        base_url: str | None = None,
        caller: str | None = None,
        caller_service: str | None = None,
        caller_agent: str | None = None,
        secrets_dir: Path | None = None,
    ) -> Self:
        desired_caller = caller or caller_service or caller_agent
        if isinstance(client, BaseServiceClient):
            if desired_caller and not client.caller:
                return cls(
                    http_client=client.http_client,
                    base_url=client.base_url,
                    caller=desired_caller,
                    secrets_dir=secrets_dir or client.secrets_dir,
                )
            if isinstance(client, cls):
                return client
            return cls(
                http_client=client.http_client,
                base_url=client.base_url,
                caller=desired_caller or client.caller,
                secrets_dir=secrets_dir or client.secrets_dir,
            )
        return cls(
            http_client=client,
            base_url=base_url,
            caller=desired_caller,
            secrets_dir=secrets_dir,
        )

    def _resolve_caller_key(self, caller_name: str) -> str:
        eff_dir = (self.secrets_dir or get_secrets_dir()).resolve()
        cache_key = (eff_dir, caller_name)
        cached = self._key_cache.get(cache_key)
        if cached is not None:
            return cached
        if self.key_kind == "service":
            val = load_service_keys(self.secrets_dir)[caller_name]
        elif self.key_kind == "agent":
            val = str(load_agent_keys(self.secrets_dir)[caller_name]["key"])
        else:
            val = load_egress_keys(self.secrets_dir)[caller_name]
        self._key_cache[cache_key] = val
        return val

    def _service_headers(
        self,
        caller_override: str | None = None,
        *,
        identity_token: str | None = None,
        approval_token: str | None = None,
        idempotency_step: str | None = None,
        request_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, str]:
        eff_caller = caller_override or self.caller
        if not eff_caller and self.require_caller:
            msg = f"{type(self).__name__} requires a caller name to authenticate requests"
            raise ValueError(msg)
        hdrs: dict[str, str] = {}
        if eff_caller:
            hdrs[_AUTH_HEADER_BY_KIND[self.key_kind]] = self._resolve_caller_key(eff_caller)
        if identity_token:
            hdrs[HEADER_IDENTITY] = identity_token
        if approval_token:
            hdrs[HEADER_APPROVAL] = approval_token
        if idempotency_step:
            hdrs[HEADER_IDEMPOTENCY_STEP] = idempotency_step
        if request_id:
            hdrs[HEADER_REQUEST_ID] = request_id
        if conversation_id:
            hdrs[HEADER_CONVERSATION_ID] = conversation_id
        return hdrs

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
        target = (
            path
            if str(self._client.base_url) or path.startswith(("http://", "https://"))
            else f"{self.base_url}{path}"
        )
        try:
            resp = await self._client.request(
                method,
                target,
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

    async def proxy_request(
        self,
        method: str,
        subpath: str,
        *,
        identity_token: str,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
    ) -> httpx.Response:
        hdrs = {HEADER_IDENTITY: identity_token}
        if content and content_type:
            hdrs["content-type"] = content_type
        return await self.request_raw(
            method,
            f"/{subpath.lstrip('/')}",
            headers=hdrs,
            params=params,
            content=content,
            allow_non_2xx=True,
        )
