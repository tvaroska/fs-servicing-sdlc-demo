"""Per-agent static key authentication and fail-closed revocation check for Model Gateway (§3.4)."""

from __future__ import annotations

import contextlib
import os
import secrets
import subprocess
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import litellm

from bank.common.clients import ControlPlaneClient, ServiceClientError
from bank.common.keys import hash_key_material, load_model_keys
from model_gateway.records_logger import (
    log_model_call_to_records,
    parse_litellm_metadata_header,
    records_logger_callback,
)

# Ensure `model_gateway/config.yaml`'s `os.environ/...` references resolve when
# `litellm --config model_gateway/config.yaml` is invoked without env vars.
os.environ.setdefault("FS_MODEL_UPSTREAM", "scripted/fs-default")
os.environ.setdefault("FS_MODEL_LOCATION", "us-central1")


def _prime_gcloud_vertex_credentials() -> None:
    """Fallback to `gcloud auth print-access-token` when running live Vertex AI without ADC file."""
    upstream = os.environ.get("FS_MODEL_UPSTREAM", "")
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("VERTEXAI_PROJECT")
    if not upstream.startswith("vertex_ai/") or not project:
        return
    os.environ.setdefault("GOOGLE_CLOUD_PROJECT", project)
    os.environ.setdefault("VERTEXAI_PROJECT", project)
    if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        return
    try:
        from google.oauth2.credentials import Credentials as OAuth2Credentials

        candidates = [
            Path.home() / ".config/gcloud-personal",
            Path.home() / ".config/gcloud",
        ]
        for cfg_dir in candidates:
            env = os.environ.copy()
            if cfg_dir.is_dir():
                env["CLOUDSDK_CONFIG"] = str(cfg_dir)
            proc = subprocess.run(
                ["/usr/bin/gcloud", "auth", "print-access-token"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            token = proc.stdout.strip()
            if proc.returncode == 0 and token:
                creds = OAuth2Credentials(
                    token=token,
                    expiry=datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=50),
                    quota_project_id=project,
                )
                mapping = litellm.vertex_chat_completion._credentials_project_mapping
                mapping[(None, project)] = (creds, project)
                mapping[(None, None)] = (creds, project)
                from litellm.llms.vertex_ai.vertex_llm_base import VertexBase

                def _default_auth(
                    _self: Any,
                    _scopes: Any = None,
                    _c: Any = creds,
                    _p: str = project,
                ) -> tuple[Any, str]:
                    return (_c, _p)

                def _noop_refresh(_self: Any, _credentials: Any = None) -> None:
                    return None

                VertexBase._credentials_from_default_auth = _default_auth  # type: ignore[method-assign]
                VertexBase.refresh_auth = _noop_refresh  # type: ignore[method-assign,assignment]
                return
    except (ImportError, OSError, subprocess.SubprocessError):
        return


_prime_gcloud_vertex_credentials()

REVOKED_CACHE_TTL_SECONDS = 2.0

_default_control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None


def set_default_control_plane_client(
    client: ControlPlaneClient | httpx.AsyncClient | None,
) -> None:
    """Bind an in-process `ControlPlaneClient` or ASGI `httpx.AsyncClient` for auth checks."""
    global _default_control_plane_client
    _default_control_plane_client = client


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
        effective_client = (
            control_plane_client
            if control_plane_client is not None
            else _default_control_plane_client
        )
        self.cp_client = ControlPlaneClient.coerce(
            effective_client,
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
            "invalid_model_key",
            "Unrecognized model gateway API key",
            status_code=401,
            agent="unknown",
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
            agent=matched_agent,
        )
    return matched_agent


async def user_api_key_auth(request: Any, api_key: str) -> Any:
    """LiteLLM proxy `general_settings.custom_auth` hook."""
    req_headers: Mapping[str, Any] = {}
    raw_headers = getattr(request, "headers", None)
    if isinstance(raw_headers, Mapping):
        req_headers = raw_headers
    elif raw_headers is not None and hasattr(raw_headers, "items"):
        req_headers = dict(raw_headers.items())
    hdr_meta = parse_litellm_metadata_header(req_headers)

    try:
        agent_name = await verify_model_caller_key(api_key)
    except ModelAuthError as exc:
        eff_agent = (
            exc.agent
            if exc.agent and exc.agent != "unknown"
            else str(hdr_meta.get("agent") or "unknown")
        )
        with contextlib.suppress(ServiceClientError, httpx.HTTPError, RuntimeError):
            await log_model_call_to_records(
                request_id=str(hdr_meta.get("request_id") or "req_auth_failed"),
                conversation_id=str(hdr_meta.get("conversation_id") or "conv_auth_failed"),
                agent=eff_agent,
                model_alias="fs-default",
                model_upstream="none",
                prompt_messages=[],
                response_text=None,
                tool_calls=[],
                status="failure",
                records_client=records_logger_callback.records_client,
                records_url=records_logger_callback.records_url,
            )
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
            metadata=dict(hdr_meta),
        )
    except ImportError:
        return {
            "api_key": api_key,
            "user_id": agent_name,
            "agent": agent_name,
            "metadata": dict(hdr_meta),
        }
