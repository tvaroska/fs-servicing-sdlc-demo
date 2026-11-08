"""Core Banking auth, scope check, approval token check, and `(jti, step)` idempotency."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bank.common.approval import (
    ApprovalClaims,
    ApprovalTokenError,
    compute_values_hash,
    verify_approval_token,
)
from bank.common.identity import IdentityClaims, IdentityTokenError, verify_identity_token
from bank.common.keys import load_agent_keys
from bank.core.store import CoreStore, utc_now_iso


class CoreAuthError(PermissionError):
    """Raised when an agent key, identity token, or approval token is refused at Core Banking."""

    def __init__(self, code: str, message: str, status_code: int = 403) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


async def verify_agent_caller(
    store: CoreStore,
    agent_key: str | None,
    required_scope: str,
    *,
    request_id: str = "req_core",
) -> str:
    """Verify the caller's per-agent key, check revocation, and verify `required_scope`."""
    if not agent_key or not agent_key.strip():
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id="unknown",
            data={"reason": "missing_agent_key", "required_scope": required_scope},
        )
        raise CoreAuthError("missing_agent_key", "Missing x-fs-agent-key header", status_code=401)

    if await store.is_key_revoked(agent_key):
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id="revoked_agent",
            data={"reason": "revoked_agent_key", "required_scope": required_scope},
        )
        raise CoreAuthError("revoked_agent_key", "Agent key has been revoked", status_code=403)

    known_agents = load_agent_keys()
    for agent_name, spec in known_agents.items():
        if spec.get("key") == agent_key:
            scopes = set(spec.get("scopes") or [])
            if required_scope not in scopes:
                await store.record_event(
                    request_id=request_id,
                    event_type="blocked_attempt",
                    actor_kind="service",
                    actor_id=agent_name,
                    data={
                        "reason": "insufficient_agent_scope",
                        "agent": agent_name,
                        "required_scope": required_scope,
                    },
                )
                raise CoreAuthError(
                    "insufficient_agent_scope",
                    f"Agent {agent_name!r} lacks scope {required_scope!r}",
                    status_code=403,
                )
            return agent_name

    await store.record_event(
        request_id=request_id,
        event_type="blocked_attempt",
        actor_kind="service",
        actor_id="unknown",
        data={"reason": "invalid_agent_key", "required_scope": required_scope},
    )
    raise CoreAuthError("invalid_agent_key", "Unrecognized x-fs-agent-key", status_code=403)


async def verify_customer_scope(
    store: CoreStore,
    identity_token: str | None,
    expected_customer_id: str | None = None,
    *,
    agent_name: str = "unknown",
    request_id: str = "req_core",
) -> IdentityClaims:
    """Verify the customer's Ed25519 identity JWS and enforce `sub == expected_customer_id`."""
    if not identity_token or not identity_token.strip():
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id=agent_name,
            data={"reason": "missing_identity_token"},
        )
        raise CoreAuthError(
            "missing_identity_token",
            "Missing x-fs-identity header",
            status_code=401,
        )

    try:
        claims = verify_identity_token(identity_token, expected_role="customer")
    except IdentityTokenError as exc:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id=agent_name,
            data={"reason": "invalid_identity_token", "detail": str(exc)},
        )
        raise CoreAuthError("invalid_identity_token", str(exc), status_code=401) from exc

    if expected_customer_id is not None and claims.sub != expected_customer_id:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="customer",
            actor_id=claims.sub,
            data={
                "reason": "customer_scope_mismatch",
                "authenticated_customer": claims.sub,
                "target_customer": expected_customer_id,
                "agent": agent_name,
            },
        )
        raise CoreAuthError(
            "customer_scope_mismatch",
            f"Identity sub={claims.sub!r} cannot access customer {expected_customer_id!r}",
            status_code=403,
        )
    return claims


async def verify_and_check_idempotency(
    store: CoreStore,
    *,
    approval_token: str | None,
    agent_name: str,
    customer_id: str,
    expected_action: str,
    expected_values: Mapping[str, Any],
    idempotency_step: str | None,
    request_id: str = "req_core",
) -> tuple[ApprovalClaims, dict[str, Any] | None]:
    """Verify the Ed25519 approval token and check `(jti, step)` idempotency (`Build Plan §2.3`).

    Returns `(claims, existing_receipt_or_None)`.
    - If `idempotency_step` is explicitly supplied (`x-fs-idempotency-step`) and `(jti, step)`
      already ran with the same `vals` hash, returns `(claims, original_receipt)` so retries
      never repeat side effects.
    - If `idempotency_step` is NOT supplied (`None`) and `(jti, "default")` was already used,
      refuses the replayed token (`replayed_approval_token`) and records `blocked_attempt`.
    """
    if not approval_token or not approval_token.strip():
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id=agent_name,
            data={
                "reason": "missing_approval_token",
                "customer_id": customer_id,
                "action": expected_action,
            },
        )
        raise CoreAuthError(
            "missing_approval_token",
            "Missing x-fs-approval token for policy-gated action",
            status_code=403,
        )

    try:
        claims = verify_approval_token(
            approval_token,
            expected_aud=agent_name,
            expected_sub=customer_id,
            expected_act=expected_action,
            expected_values=expected_values,
        )
    except ApprovalTokenError as exc:
        reason = "values_hash_mismatch" if "hash mismatch" in str(exc) else "invalid_approval_token"
        if "Signature has expired" in str(exc):
            reason = "expired_approval_token"
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            actor_kind="service",
            actor_id=agent_name,
            data={
                "reason": reason,
                "customer_id": customer_id,
                "action": expected_action,
                "detail": str(exc),
            },
        )
        raise CoreAuthError(reason, str(exc), status_code=403) from exc

    step_key = idempotency_step.strip() if idempotency_step else "default"
    explicit = bool(idempotency_step and idempotency_step.strip())
    vals_hash = compute_values_hash(expected_values)

    existing = await store.backend.select_one(
        "idempotency_steps",
        where={"jti": claims.jti, "step": step_key},
    )
    if existing is not None:
        if existing.get("values_hash") != vals_hash:
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                actor_kind="service",
                actor_id=agent_name,
                data={
                    "reason": "idempotency_values_mismatch",
                    "jti": claims.jti,
                    "step": step_key,
                },
            )
            raise CoreAuthError(
                "idempotency_values_mismatch",
                "Idempotency key reused with different values hash",
                status_code=409,
            )
        if not explicit:
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                actor_kind="service",
                actor_id=agent_name,
                data={
                    "reason": "replayed_approval_token",
                    "jti": claims.jti,
                    "action": expected_action,
                },
            )
            raise CoreAuthError(
                "replayed_approval_token",
                f"Approval token {claims.jti!r} has already been consumed",
                status_code=409,
            )
        return claims, dict(existing["receipt"])

    return claims, None


async def record_idempotency_step(
    store: CoreStore,
    *,
    jti: str,
    step: str | None,
    values: Mapping[str, Any],
    receipt: Mapping[str, Any],
) -> None:
    """Save the completed `(jti, step)` receipt so future retries return the original receipt."""
    step_key = step.strip() if step else "default"
    explicit = bool(step and step.strip())
    await store.backend.insert_row(
        "idempotency_steps",
        {
            "jti": jti,
            "step": step_key,
            "explicit_step": explicit,
            "values_hash": compute_values_hash(values),
            "receipt": dict(receipt),
            "created_at": utc_now_iso(),
        },
    )
