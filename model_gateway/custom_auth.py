"""Per-agent static key authentication and revocation check for the Model Gateway (§3.4)."""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any

import httpx

from bank.common.keys import load_model_keys

if TYPE_CHECKING:
    from bank.control_plane.store import ControlPlaneStore

DEFAULT_CONTROL_PLANE_URL = "http://localhost:8000"
REVOKED_CACHE_TTL_SECONDS = 2.0


class ModelAuthError(PermissionError):
    """Raised when a model gateway caller presents a missing, unknown, or revoked key."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class RevokedKeyCache:
    """Short-lived (2s) cache of revoked keys from the Control Plane."""

    def __init__(
        self,
        *,
        control_plane_store: ControlPlaneStore | None = None,
        control_plane_client: httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        ttl_seconds: float = REVOKED_CACHE_TTL_SECONDS,
    ) -> None:
        self.control_plane_store = control_plane_store
        self.control_plane_client = control_plane_client
        self.control_plane_url = control_plane_url
        self.ttl_seconds = ttl_seconds
        self._cached_keys: set[str] = set()
        self._expires_at: float = 0.0

    async def is_revoked(self, raw_key: str) -> bool:
        now = time.monotonic()
        if now >= self._expires_at:
            self._cached_keys = await self._fetch_revoked()
            self._expires_at = now + self.ttl_seconds
        return raw_key in self._cached_keys

    async def _fetch_revoked(self) -> set[str]:
        if self.control_plane_store is not None:
            rows = await self.control_plane_store.backend.select_rows("revoked_keys")
            return {str(r["key_value"]) for r in rows}
        if self.control_plane_client is not None:
            resp = await self.control_plane_client.get("/catalog/revoked-keys")
            if resp.status_code == 200:
                return set(resp.json().get("revoked_keys") or [])
        base = self.control_plane_url or os.getenv("FS_CONTROL_PLANE_URL")
        if base:
            try:
                async with httpx.AsyncClient(base_url=base, timeout=3.0) as client:
                    resp = await client.get("/catalog/revoked-keys")
                    if resp.status_code == 200:
                        return set(resp.json().get("revoked_keys") or [])
            except httpx.HTTPError:
                pass
        return set()


async def verify_model_caller_key(
    api_key: str | None,
    *,
    revoked_cache: RevokedKeyCache | None = None,
    control_plane_store: ControlPlaneStore | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
) -> str:
    """Validate `api_key` against `secrets/model_keys.yaml` and check revocation."""
    if not api_key:
        raise ModelAuthError("missing_model_key", "Missing model gateway API key")
    clean_key = api_key.removeprefix("Bearer ").strip()
    if not clean_key:
        raise ModelAuthError("missing_model_key", "Empty model gateway API key")

    model_keys = load_model_keys()
    matched_agent: str | None = None
    for agent_name, configured_key in model_keys.items():
        if configured_key == clean_key:
            matched_agent = agent_name
            break

    if matched_agent is None:
        raise ModelAuthError("invalid_model_key", "Unrecognized model gateway API key")

    cache = revoked_cache or RevokedKeyCache(
        control_plane_store=control_plane_store,
        control_plane_client=control_plane_client,
        control_plane_url=control_plane_url,
    )
    if await cache.is_revoked(clean_key):
        raise ModelAuthError(
            "revoked_model_key",
            f"Model gateway key for agent {matched_agent!r} has been revoked",
        )
    return matched_agent


async def user_api_key_auth(request: Any, api_key: str) -> Any:
    """LiteLLM proxy `general_settings.custom_auth` hook."""
    del request
    try:
        agent_name = await verify_model_caller_key(api_key)
    except ModelAuthError as exc:
        try:
            from litellm.proxy._types import ProxyException
        except ImportError:
            raise exc from None
        status_code = 403 if exc.code == "revoked_model_key" else 401
        raise ProxyException(
            message=exc.message,
            type="authentication_error",
            param="api_key",
            code=status_code,
        ) from exc

    try:
        from litellm.proxy._types import UserAPIKeyAuth

        return UserAPIKeyAuth(
            api_key=api_key,
            user_id=agent_name,
            user_email=agent_name,
        )
    except ImportError:
        return {"api_key": api_key, "user_id": agent_name, "agent": agent_name}
