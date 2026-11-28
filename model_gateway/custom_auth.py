"""Per-agent static key authentication, route surface guard, and fail-closed revocation (§3.4)."""

from __future__ import annotations

import contextlib
import secrets
import sys
import time
from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

import httpx

from bank.common.clients import ControlPlaneClient, ServiceClientError
from bank.common.keys import hash_key_material, load_model_keys
from model_gateway.records_logger import (
    log_model_call_to_records,
    parse_litellm_metadata_header,
    records_logger_callback,
)

REVOKED_CACHE_TTL_SECONDS = 2.0

ALLOWED_PROXY_PATHS: frozenset[str] = frozenset(
    {
        "/v1/chat/completions",
        "/health/liveliness",
        "/health/liveness",
        "/health/readiness",
    }
)
ALLOWED_AGENT_AUTH_PATHS: frozenset[str] = frozenset({"/v1/chat/completions"})

_PROXY_REVOKED_CACHE: ContextVar[RevokedKeyCache | None] = ContextVar(
    "fs_proxy_revoked_cache", default=None
)
_startup_revoked_cache: RevokedKeyCache | None = None
_proxy_shutdown_registered: bool = False


class ModelAuthError(PermissionError):
    """Raised when a model gateway caller presents an invalid, revoked, or unverifiable key."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 401,
        agent: str = "unknown",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.agent = agent


class RevokedKeyCache:
    """Short-lived (2s) fail-closed cache of SHA-256 revoked key hashes from Control Plane."""

    def __init__(
        self,
        *,
        control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        ttl_seconds: float = REVOKED_CACHE_TTL_SECONDS,
    ) -> None:
        self.cp_client = ControlPlaneClient.coerce(
            control_plane_client,
            base_url=control_plane_url,
            caller_service="model_gateway",
        )
        self.ttl_seconds = ttl_seconds
        self._cached_hashes: set[str] = set()
        self._expires_at: float = 0.0

    async def is_revoked(self, raw_key: str) -> bool:
        now = time.monotonic()
        if now >= self._expires_at:
            self._cached_hashes = await self._fetch_revoked()
            self._expires_at = now + self.ttl_seconds
        return hash_key_material(raw_key) in self._cached_hashes

    async def _fetch_revoked(self) -> set[str]:
        try:
            return await self.cp_client.get_revoked_key_hashes(caller_service="model_gateway")
        except ServiceClientError as exc:
            raise ModelAuthError(
                "revocation_check_failed",
                f"Revoked-key lookup failed closed: {exc.message}",
                status_code=503,
            ) from exc

    async def aclose(self) -> None:
        """Close the underlying `ControlPlaneClient` HTTP pool."""
        await self.cp_client.aclose()


def lock_down_proxy_app(app: Any) -> None:
    """Disable docs/OpenAPI/UI and restrict proxy routes to `/v1/chat/completions` + health."""
    app.openapi_url = None
    app.docs_url = None
    app.redoc_url = None
    app.openapi_schema = None
    router = getattr(app, "router", None)
    routes = getattr(router, "routes", None)
    if isinstance(routes, list):
        routes[:] = [
            route for route in routes if getattr(route, "path", None) in ALLOWED_PROXY_PATHS
        ]


async def _shutdown_proxy_gateway() -> None:
    global _startup_revoked_cache
    if _startup_revoked_cache is not None:
        await _startup_revoked_cache.aclose()
        _startup_revoked_cache = None
    await records_logger_callback.aclose()


def startup_proxy_gateway() -> RevokedKeyCache:
    """Build the shared `RevokedKeyCache` once at proxy startup and lock down proxy routes."""
    global _startup_revoked_cache, _proxy_shutdown_registered
    if _startup_revoked_cache is None:
        _startup_revoked_cache = RevokedKeyCache()

    proxy_mod = sys.modules.get("litellm.proxy.proxy_server")
    proxy_app = getattr(proxy_mod, "app", None) if proxy_mod is not None else None
    if proxy_app is not None:
        lock_down_proxy_app(proxy_app)
        if not _proxy_shutdown_registered:
            add_handler = getattr(proxy_app, "add_event_handler", None)
            if callable(add_handler):
                add_handler("shutdown", _shutdown_proxy_gateway)
            _proxy_shutdown_registered = True

    return _startup_revoked_cache


async def verify_model_caller_key(
    api_key: str | None,
    *,
    revoked_cache: RevokedKeyCache | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
) -> str:
    """Validate `api_key` against `secrets/model_keys.yaml` and verify revocation fail-closed."""
    if not api_key:
        raise ModelAuthError("missing_model_key", "Missing model gateway API key", status_code=401)
    clean_key = api_key.removeprefix("Bearer ").strip()
    if not clean_key:
        raise ModelAuthError("missing_model_key", "Empty model gateway API key", status_code=401)

    model_keys = load_model_keys()
    matched_agent: str | None = None
    for agent_name, configured_key in model_keys.items():
        if secrets.compare_digest(configured_key, clean_key):
            matched_agent = agent_name
            break

    if matched_agent is None:
        raise ModelAuthError(
            "invalid_model_key",
            "Unrecognized model gateway API key",
            status_code=401,
            agent="unknown",
        )

    owned_cache = revoked_cache is None
    cache = revoked_cache or RevokedKeyCache(
        control_plane_client=control_plane_client,
        control_plane_url=control_plane_url,
    )
    try:
        if await cache.is_revoked(clean_key):
            raise ModelAuthError(
                "revoked_model_key",
                f"Model gateway key for agent {matched_agent!r} has been revoked",
                status_code=403,
                agent=matched_agent,
            )
    finally:
        if owned_cache and control_plane_client is None:
            await cache.aclose()
    return matched_agent


def _proxy_error(message: str, *, error_type: str, param: str, code: int) -> Exception:
    try:
        from litellm.proxy._types import ProxyException

        return ProxyException(
            message=message,
            type=error_type,
            param=param,
            code=code,
        )
    except ImportError:
        return ModelAuthError(error_type, message, status_code=code)


async def user_api_key_auth(request: Any, api_key: str) -> Any:
    """LiteLLM proxy `general_settings.custom_auth` hook."""
    req_url = getattr(request, "url", None)
    req_path = str(getattr(req_url, "path", "") or "")
    if req_path and req_path not in ALLOWED_AGENT_AUTH_PATHS:
        raise _proxy_error(
            f"Route {req_path!r} is not permitted for agent keys",
            error_type="permission_error",
            param="path",
            code=403,
        )

    req_headers: Mapping[str, Any] = {}
    raw_headers = getattr(request, "headers", None)
    if isinstance(raw_headers, Mapping):
        req_headers = raw_headers
    elif raw_headers is not None and hasattr(raw_headers, "items"):
        req_headers = dict(raw_headers.items())
    hdr_meta = parse_litellm_metadata_header(req_headers)

    active_cache = _PROXY_REVOKED_CACHE.get() or _startup_revoked_cache
    try:
        agent_name = await verify_model_caller_key(api_key, revoked_cache=active_cache)
    except ModelAuthError as exc:
        is_known_agent = bool(exc.agent and exc.agent != "unknown")
        eff_agent = exc.agent if is_known_agent else "unknown"
        eff_req_id = (
            str(hdr_meta.get("request_id") or "req_auth_failed")
            if is_known_agent
            else "req_auth_failed"
        )
        eff_conv_id = (
            str(hdr_meta.get("conversation_id") or "conv_auth_failed")
            if is_known_agent
            else "conv_auth_failed"
        )
        with contextlib.suppress(ServiceClientError, httpx.HTTPError, RuntimeError):
            await log_model_call_to_records(
                request_id=eff_req_id,
                conversation_id=eff_conv_id,
                agent=eff_agent,
                model_alias="fs-default",
                model_upstream="none",
                prompt_messages=[],
                response_text=None,
                tool_calls=[],
                status="failure",
                records_client=records_logger_callback._resolve_records_client(),
                records_url=records_logger_callback.records_url,
            )
        raise _proxy_error(
            exc.message,
            error_type="authentication_error",
            param="api_key",
            code=exc.status_code,
        ) from exc

    json_fn = getattr(request, "json", None)
    if callable(json_fn):
        body: Any = None
        with contextlib.suppress(Exception):
            body = await json_fn()
        if isinstance(body, Mapping) and bool(body.get("stream")):
            raise _proxy_error(
                "Streaming (stream=true) is disabled on model gateway",
                error_type="invalid_request_error",
                param="stream",
                code=400,
            )

    try:
        from litellm.proxy._types import UserAPIKeyAuth

        return UserAPIKeyAuth(
            api_key=api_key,
            user_id=agent_name,
            user_email=agent_name,
            metadata=dict(hdr_meta),
        )
    except ImportError:
        return {
            "api_key": api_key,
            "user_id": agent_name,
            "agent": agent_name,
            "metadata": dict(hdr_meta),
        }


def __getattr__(name: str) -> Any:
    if name == "proxy_user_api_key_auth":
        startup_proxy_gateway()
        return user_api_key_auth
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
