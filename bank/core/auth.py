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
from bank.common.events import BlockedAttemptEventData
from bank.common.http_auth import match_constant_time_key
from bank.common.identity import (
    AGENT_OR_BANK_AUDIENCES,
    IdentityClaims,
    IdentityTokenError,
    verify_identity_token,
)
from bank.common.keys import load_agent_keys
from bank.common.store import StorageTransaction
from bank.core.store import CoreStore, RevocationLookupError, utc_now_iso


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
    """Verify the caller's per-agent key, fail closed on revocation, and verify `required_scope`."""
    if not agent_key or not agent_key.strip():
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(reason="missing_agent_key", required_scope=required_scope),
        )
        raise CoreAuthError("missing_agent_key", "Missing x-fs-agent-key header", status_code=401)

    try:
        revoked = await store.is_key_revoked(agent_key)
    except RevocationLookupError as exc:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(reason="revocation_check_failed", detail=str(exc)),
        )
        raise CoreAuthError(
            "revocation_check_failed",
            "Unable to verify key revocation status; failing closed",
            status_code=503,
        ) from exc

    if revoked:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(reason="revoked_agent_key", required_scope=required_scope),
        )
        raise CoreAuthError("revoked_agent_key", "Agent key has been revoked", status_code=403)

    known_agents = load_agent_keys()
    key_map = {name: str(spec.get("key") or "") for name, spec in known_agents.items()}
    matched_agent = match_constant_time_key(agent_key, key_map)
    if matched_agent is not None:
        scopes = set(known_agents[matched_agent].get("scopes") or [])
        if required_scope not in scopes:
            await store.record_event(
                request_id=request_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(
                    reason="insufficient_agent_scope",
                    agent=matched_agent,
                    required_scope=required_scope,
                ),
            )
            raise CoreAuthError(
                "insufficient_agent_scope",
                f"Agent {matched_agent!r} lacks scope {required_scope!r}",
                status_code=403,
            )
        return matched_agent

    await store.record_event(
        request_id=request_id,
        event_type="blocked_attempt",
        data=BlockedAttemptEventData(reason="invalid_agent_key", required_scope=required_scope),
    )
    raise CoreAuthError("invalid_agent_key", "Unrecognized x-fs-agent-key", status_code=403)


async def verify_customer_scope(
    store: CoreStore,
    identity_token: str | None,
    expected_customer_id: str | None = None,
    *,
    agent_name: str = "unknown",
    request_id: str = "req_core",
    allow_control_plane_staff: bool = False,
) -> IdentityClaims:
    """Verify the customer's Ed25519 identity JWS and enforce `sub == expected_customer_id`."""
    if not identity_token or not identity_token.strip():
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(reason="missing_identity_token", agent=agent_name),
        )
        raise CoreAuthError(
            "missing_identity_token",
            "Missing x-fs-identity header",
            status_code=401,
        )

    allowed_roles: set[Any] = (
        {"customer", "ops", "risk", "coo"}
        if allow_control_plane_staff and agent_name == "control_plane"
        else {"customer"}
    )
    try:
        claims = verify_identity_token(
            identity_token,
            expected_role=allowed_roles,
            expected_audience=AGENT_OR_BANK_AUDIENCES,
        )
    except IdentityTokenError as exc:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(reason="invalid_identity_token", detail=str(exc)),
        )
        raise CoreAuthError("invalid_identity_token", str(exc), status_code=401) from exc

    if (
        claims.role == "customer"
        and expected_customer_id is not None
        and claims.sub != expected_customer_id
    ):
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            identity_token=identity_token,
            data=BlockedAttemptEventData(
                reason="customer_scope_mismatch",
                authenticated_customer=claims.sub,
                target_customer=expected_customer_id,
                agent=agent_name,
            ),
        )
        raise CoreAuthError(
            "customer_scope_mismatch",
            f"Identity sub={claims.sub!r} cannot access customer {expected_customer_id!r}",
            status_code=403,
        )
    return claims


async def verify_approval_envelope(
    store: CoreStore,
    *,
    approval_token: str | None,
    agent_name: str,
    customer_id: str,
    expected_action: str,
    default_step: str,
    allowed_route_steps: frozenset[str],
    idempotency_step: str | None,
    expected_values: Mapping[str, Any] | None = None,
    request_id: str = "req_core",
) -> tuple[ApprovalClaims, str, bool]:
    """Verify Ed25519 approval signature, audience, subject, route action, and allowed step."""
    if not approval_token or not approval_token.strip():
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(
                reason="missing_approval_token",
                customer_id=customer_id,
                action=expected_action,
            ),
        )
        raise CoreAuthError(
            "missing_approval_token",
            "Missing x-fs-approval token for policy-gated action",
            status_code=403,
        )

    explicit = bool(idempotency_step and idempotency_step.strip())
    step_key = idempotency_step.strip() if explicit and idempotency_step else default_step
    if step_key not in allowed_route_steps:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(
                reason="unapproved_idempotency_step",
                customer_id=customer_id,
                action=expected_action,
                step=step_key,
            ),
        )
        raise CoreAuthError(
            "unapproved_idempotency_step",
            f"Step {step_key!r} is not allowed on route for {expected_action!r}",
            status_code=403,
        )

    try:
        claims = verify_approval_token(
            approval_token,
            expected_aud=agent_name,
            expected_sub=customer_id,
            expected_act=expected_action,
            expected_values=expected_values,
            expected_step=step_key,
        )
    except ApprovalTokenError as exc:
        err_text = str(exc)
        if "hash mismatch" in err_text:
            reason = "values_hash_mismatch"
        elif "step" in err_text and "not permitted" in err_text:
            reason = "unapproved_idempotency_step"
        elif "Signature has expired" in err_text:
            reason = "expired_approval_token"
        else:
            reason = "invalid_approval_token"
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(
                reason=reason,
                customer_id=customer_id,
                action=expected_action,
                detail=err_text,
            ),
        )
        raise CoreAuthError(reason, err_text, status_code=403) from exc

    return claims, step_key, explicit


async def verify_executed_values_hash(
    store: CoreStore,
    *,
    claims: ApprovalClaims,
    executed_values: Mapping[str, Any],
    customer_id: str,
    action: str,
    request_id: str,
) -> str:
    """Compute SHA-256 over the exact executed parameters and enforce match with `claims.vals`."""
    vals_hash = compute_values_hash(executed_values)
    if vals_hash != claims.vals:
        await store.record_event(
            request_id=request_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(
                reason="values_hash_mismatch",
                customer_id=customer_id,
                action=action,
                jti=claims.jti,
            ),
        )
        raise CoreAuthError(
            "values_hash_mismatch",
            "Approval token values hash mismatch (executed parameters differ from approved values)",
            status_code=403,
        )
    return vals_hash


async def check_idempotency_in_tx(
    tx: StorageTransaction,
    *,
    jti: str,
    step_key: str,
    explicit: bool,
    vals_hash: str,
) -> dict[str, Any] | None:
    """Check `(jti, step_key)` inside an open `StorageTransaction`."""
    existing = await tx.select_one(
        "idempotency_steps",
        where={"jti": jti, "step": step_key},
    )
    if existing is None:
        return None
    if existing.get("values_hash") != vals_hash:
        raise CoreAuthError(
            "idempotency_values_mismatch",
            "Idempotency key reused with different values hash",
            status_code=409,
        )
    if not explicit:
        raise CoreAuthError(
            "replayed_approval_token",
            f"Approval token {jti!r} has already been consumed",
            status_code=409,
        )
    return dict(existing["receipt"])


async def record_idempotency_in_tx(
    tx: StorageTransaction,
    *,
    jti: str,
    step_key: str,
    explicit: bool,
    vals_hash: str,
    receipt: Mapping[str, Any],
) -> None:
    """Insert `(jti, step_key)` inside an open `StorageTransaction`."""
    await tx.insert_row(
        "idempotency_steps",
        {
            "jti": jti,
            "step": step_key,
            "explicit_step": explicit,
            "values_hash": vals_hash,
            "receipt": dict(receipt),
            "created_at": utc_now_iso(),
        },
    )
