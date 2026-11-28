"""Ed25519 JWS approval token issuance and dual verification (Build Plan §2.3)."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal

import jwt
from pydantic import BaseModel, Field, ValidationError

from bank.common.canonical import sha256_canonical
from bank.common.ids import new_approval_id
from bank.common.keys import load_private_key_pem, load_public_key_pem

APPROVAL_ISSUER: Literal["springfield-control-plane"] = "springfield-control-plane"
DEFAULT_APPROVAL_TTL_SECONDS = 600

ACTION_ALLOWED_STEPS: dict[str, tuple[str, ...]] = {
    "address_change": ("address_change",),
    "open_account": ("fund", "open"),
    "close_account": ("transfer", "close", "cancel_card", "compensate_transfer"),
    "replace_card": ("replace_card",),
    "freeze_card": ("freeze_card",),
    "mail_hold": ("mail_hold",),
}


def allowed_steps_for_action(act: str) -> list[str]:
    """Return the fixed list of idempotency step names permitted for `act`."""
    if act in ACTION_ALLOWED_STEPS:
        return list(ACTION_ALLOWED_STEPS[act])
    return [act]


class ApprovalTokenError(ValueError):
    """Raised when an approval token is missing, invalid, expired, or mismatched."""


class ApprovalStepRecord(BaseModel):
    """Completed sign-off step recorded inside an approval token."""

    type: Literal["consent", "otp", "staff"]
    at: str
    by: str | None = None
    callback: str | None = None


class ApprovalClaims(BaseModel):
    """Verified claims from a Control Plane approval JWS."""

    iss: Literal["springfield-control-plane"] = APPROVAL_ISSUER
    aud: str
    jti: str
    sub: str
    act: str
    vals: str
    allowed_steps: list[str] = Field(default_factory=list)
    steps: list[ApprovalStepRecord] = Field(default_factory=list)
    policy: str
    req: str
    iat: int
    exp: int


def compute_values_hash(values: Mapping[str, Any]) -> str:
    """Compute the SHA-256 hex digest of the canonical JSON of exact action values."""
    return sha256_canonical(values)


def issue_approval_token(
    *,
    aud: str,
    sub: str,
    act: str,
    values: Mapping[str, Any],
    steps: Sequence[ApprovalStepRecord | Mapping[str, Any]],
    policy_hash: str,
    request_id: str,
    jti: str | None = None,
    allowed_steps: Sequence[str] | None = None,
    ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
    private_key_pem: bytes | None = None,
    now: int | None = None,
) -> str:
    """Issue a compact Ed25519 approval JWS bound to exact values (`vals`) and `allowed_steps`."""
    issued_at = now if now is not None else int(time.time())
    token_id = jti or new_approval_id()
    step_models = [
        s if isinstance(s, ApprovalStepRecord) else ApprovalStepRecord.model_validate(s)
        for s in steps
    ]
    resolved_allowed = (
        [str(s) for s in allowed_steps]
        if allowed_steps is not None
        else allowed_steps_for_action(act)
    )
    claims = ApprovalClaims(
        aud=aud,
        jti=token_id,
        sub=sub,
        act=act,
        vals=compute_values_hash(values),
        allowed_steps=resolved_allowed,
        steps=step_models,
        policy=policy_hash,
        req=request_id,
        iat=issued_at,
        exp=issued_at + ttl_seconds,
    )
    key = private_key_pem or load_private_key_pem("control_plane_approval")
    return jwt.encode(
        claims.model_dump(mode="json"),
        key,
        algorithm="EdDSA",
    )


def verify_approval_token(
    token: str,
    *,
    expected_aud: str,
    expected_sub: str | None = None,
    expected_act: str | None = None,
    expected_values: Mapping[str, Any] | None = None,
    expected_step: str | None = None,
    public_key_pem: bytes | None = None,
) -> ApprovalClaims:
    """Verify approval token signature, expiry, audience, subject, action, values, and step."""
    if not token or not token.strip():
        msg = "Approval token is missing"
        raise ApprovalTokenError(msg)
    if not expected_aud or not expected_aud.strip():
        msg = "Approval token expected audience is required"
        raise ApprovalTokenError(msg)
    key = public_key_pem or load_public_key_pem("control_plane_approval")
    try:
        decoded = jwt.decode(
            token,
            key,
            algorithms=["EdDSA"],
            issuer=APPROVAL_ISSUER,
            audience=expected_aud,
            options={
                "require": [
                    "iss",
                    "aud",
                    "jti",
                    "sub",
                    "act",
                    "vals",
                    "allowed_steps",
                    "steps",
                    "policy",
                    "req",
                    "iat",
                    "exp",
                ],
                "verify_aud": True,
            },
        )
        claims = ApprovalClaims.model_validate(decoded)
    except (jwt.PyJWTError, ValidationError, ValueError, TypeError) as exc:
        msg = f"Invalid approval token: {exc}"
        raise ApprovalTokenError(msg) from exc

    if expected_sub is not None and claims.sub != expected_sub:
        msg = f"Approval token subject mismatch: token sub={claims.sub!r} != {expected_sub!r}"
        raise ApprovalTokenError(msg)
    if expected_act is not None and claims.act != expected_act:
        msg = f"Approval token action mismatch: token act={claims.act!r} != {expected_act!r}"
        raise ApprovalTokenError(msg)
    if expected_step is not None and expected_step not in claims.allowed_steps:
        msg = (
            f"Approval token step {expected_step!r} is not permitted for action "
            f"{claims.act!r} (allowed={claims.allowed_steps})"
        )
        raise ApprovalTokenError(msg)
    if expected_values is not None:
        actual_hash = compute_values_hash(expected_values)
        if claims.vals != actual_hash:
            msg = "Approval token values hash mismatch (exact values differ from approved values)"
            raise ApprovalTokenError(msg)

    return claims
