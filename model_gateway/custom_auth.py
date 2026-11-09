"""Per-agent static key authentication and fail-closed revocation check for Model Gateway (§3.4)."""

from __future__ import annotations

import secrets
import time
from typing import Any

import httpx

from bank.common.clients import ControlPlaneClient, ServiceClientError
from bank.common.keys import hash_key_material, load_model_keys

REVOKED_CACHE_TTL_SECONDS = 2.0


class ModelAuthError(PermissionError):
    """Raised when a model gateway caller presents an invalid, revoked, or unverifiable key."""

    def __init__(self, code: str, message: str, *, status_code: int = 401) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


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
            "invalid_model_key", "Unrecognized model gateway API key", status_code=401
        )

    cache = revoked_cache or RevokedKeyCache(
        control_plane_client=control_plane_client,
        control_plane_url=control_plane_url,
    )
    if await cache.is_revoked(clean_key):
        raise ModelAuthError(
            "revoked_model_key",
            f"Model gateway key for agent {matched_agent!r} has been revoked",
            status_code=403,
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
        raise ProxyException(
            message=exc.message,
            type="authentication_error",
            param="api_key",
            code=exc.status_code,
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
