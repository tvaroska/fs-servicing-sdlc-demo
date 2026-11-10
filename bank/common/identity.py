"""Ed25519 JWS identity token issuance and verification (Build Plan §2.2)."""

from __future__ import annotations

import time
from typing import Literal

import jwt
from pydantic import BaseModel, ValidationError
from ulid import ULID

from bank.common.keys import load_private_key_pem, load_public_key_pem

Role = Literal["customer", "ops", "risk", "coo", "auditor"]

IDENTITY_ISSUER: Literal["springfield-web"] = "springfield-web"
IDENTITY_AUDIENCE: Literal["springfield-bank"] = "springfield-bank"
DEFAULT_IDENTITY_TTL_SECONDS = 900


class IdentityTokenError(ValueError):
    """Raised when an identity token is missing, invalid, expired, or unauthorized."""


class IdentityRoleError(IdentityTokenError):
    """Raised when a valid identity token lacks the required role for an endpoint."""


class IdentityClaims(BaseModel):
    """Verified claims from a Springfield Savings identity JWS."""

    iss: Literal["springfield-web"] = IDENTITY_ISSUER
    aud: Literal["springfield-bank"] = IDENTITY_AUDIENCE
    sub: str
    role: Role
    sid: str
    iat: int
    exp: int


def issue_identity_token(
    sub: str,
    role: Role,
    *,
    sid: str | None = None,
    ttl_seconds: int = DEFAULT_IDENTITY_TTL_SECONDS,
    private_key_pem: bytes | None = None,
    now: int | None = None,
) -> str:
    """Issue a compact EdDSA (Ed25519) JWS identity token."""
    issued_at = now if now is not None else int(time.time())
    session_id = sid or f"sid_{str(ULID()).lower()}"
    claims = IdentityClaims(
        sub=sub,
        role=role,
        sid=session_id,
        iat=issued_at,
        exp=issued_at + ttl_seconds,
    )
    key = private_key_pem or load_private_key_pem("web_identity")
    return jwt.encode(
        claims.model_dump(mode="json"),
        key,
        algorithm="EdDSA",
    )


def verify_identity_token(
    token: str,
    *,
    public_key_pem: bytes | None = None,
    expected_role: Role | set[Role] | None = None,
) -> IdentityClaims:
    """Verify an EdDSA identity token and optionally enforce `expected_role`."""
    if not token or not token.strip():
        msg = "Identity token is missing"
        raise IdentityTokenError(msg)
    key = public_key_pem or load_public_key_pem("web_identity")
    try:
        decoded = jwt.decode(
            token,
            key,
            algorithms=["EdDSA"],
            issuer=IDENTITY_ISSUER,
            audience=IDENTITY_AUDIENCE,
            options={"require": ["iss", "aud", "sub", "role", "sid", "iat", "exp"]},
        )
        claims = IdentityClaims.model_validate(decoded)
    except (jwt.PyJWTError, ValidationError, ValueError, TypeError) as exc:
        msg = f"Invalid identity token: {exc}"
        raise IdentityTokenError(msg) from exc

    if expected_role is not None:
        allowed = {expected_role} if isinstance(expected_role, str) else expected_role
        if claims.role not in allowed:
            msg = f"Role {claims.role!r} is not permitted (expected {sorted(allowed)})"
            raise IdentityRoleError(msg)

    return claims
