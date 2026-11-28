"""Shared FastAPI HTTP authentication dependencies and constant-time key lookup."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import Header, HTTPException, Request

from bank.common.identity import (
    IDENTITY_AUDIENCE,
    IdentityClaims,
    IdentityRoleError,
    IdentityTokenError,
    Role,
    verify_identity_token,
)
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys

RevocationChecker = Callable[[Request, str], Awaitable[None]]


def match_constant_time_key(
    provided_key: str | None,
    known_keys: Mapping[str, str],
) -> str | None:
    """Return the caller name matching `provided_key` in constant time, or `None`."""
    if not provided_key:
        return None
    for name, expected in known_keys.items():
        if expected and secrets.compare_digest(provided_key, expected):
            return name
    return None


def verify_identity_or_raise(
    identity_header: str | None,
    *,
    expected_role: Role | set[Role] | None = None,
    expected_audience: str | set[str] | frozenset[str] = IDENTITY_AUDIENCE,
    missing_detail: str = "Missing x-fs-identity header",
) -> IdentityClaims:
    """Verify `x-fs-identity` and map invalid tokens to `401` and wrong roles to `403`."""
    if not identity_header or not identity_header.strip():
        raise HTTPException(status_code=401, detail=missing_detail)
    try:
        return verify_identity_token(
            identity_header,
            expected_role=expected_role,
            expected_audience=expected_audience,
        )
    except IdentityRoleError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except IdentityTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def make_role_dependency(
    allowed_roles: set[Role] | None = None,
    *,
    expected_audience: str | set[str] | frozenset[str] = IDENTITY_AUDIENCE,
) -> Callable[..., tuple[IdentityClaims, str]]:
    """Build a FastAPI dependency enforcing `x-fs-identity` (and optional `allowed_roles`)."""

    def dependency(
        identity_header: str | None = Header(default=None, alias=HEADER_IDENTITY),
    ) -> tuple[IdentityClaims, str]:
        claims = verify_identity_or_raise(
            identity_header,
            expected_role=allowed_roles,
            expected_audience=expected_audience,
        )
        return claims, str(identity_header)

    return dependency


async def resolve_optional_service_caller(
    request: Request,
    service_key: str | None,
    *,
    revocation_checker: RevocationChecker | None = None,
    secrets_dir: Path | None = None,
) -> str | None:
    """Resolve optional `x-fs-service-key` (`None` if absent; `403` if invalid or revoked)."""
    if not service_key:
        return None
    caller = match_constant_time_key(service_key, load_service_keys(secrets_dir))
    if caller is None:
        raise HTTPException(status_code=403, detail="Invalid service key")
    if revocation_checker is not None:
        await revocation_checker(request, service_key)
    return caller


def make_service_dependency(
    *,
    allowed_services: set[str] | frozenset[str] | None = None,
    revocation_checker: RevocationChecker | None = None,
    secrets_dir: Path | None = None,
) -> Callable[..., Awaitable[str]]:
    """Build a FastAPI dependency requiring `x-fs-service-key` (`401` missing, `403` invalid)."""

    async def dependency(
        request: Request,
        service_key: str | None = Header(default=None, alias=HEADER_SERVICE_KEY),
    ) -> str:
        if not service_key:
            raise HTTPException(status_code=401, detail="Missing x-fs-service-key header")
        caller = await resolve_optional_service_caller(
            request,
            service_key,
            revocation_checker=revocation_checker,
            secrets_dir=secrets_dir,
        )
        if caller is None:
            raise HTTPException(status_code=401, detail="Missing x-fs-service-key header")
        if allowed_services is not None and caller not in allowed_services:
            raise HTTPException(
                status_code=403,
                detail=f"Service {caller!r} is not permitted for this route",
            )
        return caller

    return dependency


def lazy_app_getattr(module_name: str, attr_name: str, factory: Callable[[], Any]) -> Any:
    """Standard module `__getattr__` helper exposing lazy `app` without import-time creation."""
    if attr_name == "app":
        return factory()
    msg = f"module {module_name!r} has no attribute {attr_name!r}"
    raise AttributeError(msg)
