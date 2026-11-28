"""Approval creation, consent recording, and Ed25519 approval token issuance (Pass E1)."""

from __future__ import annotations

import secrets
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from bank.common.approval import compute_values_hash, issue_approval_token
from bank.common.events import (
    ApprovalRequestedEventData,
    ConsentGivenEventData,
    PolicyDecidedEventData,
    TokenIssuedEventData,
)
from bank.common.ids import new_approval_id
from bank.control_plane.otp import has_valid_plan_otp_window
from bank.control_plane.policy import PolicyDecision
from bank.control_plane.store import ControlPlaneStore, utc_now_iso

PENDING_APPROVAL_TTL_SECONDS = 1800
TERMINAL_APPROVAL_STATUSES: frozenset[str] = frozenset(
    {"approved", "rejected", "locked", "expired"}
)


def is_approval_expired(
    row: Mapping[str, Any],
    *,
    now_epoch: int | None = None,
    ttl_seconds: int = PENDING_APPROVAL_TTL_SECONDS,
) -> bool:
    """Return True when a pending approval has exceeded `ttl_seconds` since `created_at`."""
    raw = str(row.get("created_at") or "").strip()
    if not raw:
        return False
    try:
        created_dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    now = float(now_epoch) if now_epoch is not None else time.time()
    return (now - created_dt.timestamp()) > ttl_seconds


def sanitize_approval_row(
    row: Mapping[str, Any],
    *,
    include_token: bool = False,
) -> dict[str, Any]:
    """Strip OTP material (`otp_hmac` / `otp_code`) and conditionally strip `token`."""
    cleaned = dict(row)
    cleaned.pop("otp_hmac", None)
    cleaned.pop("otp_code", None)
    if not include_token:
        cleaned.pop("token", None)
    return cleaned


def _steps_satisfied(
    required_steps: Sequence[str],
    completed_steps: Sequence[Any],
    *,
    callback_required: bool,
) -> bool:
    completed_maps = [s for s in completed_steps if isinstance(s, Mapping)]
    completed_types = {str(s.get("type")) for s in completed_maps}
    if not all(step in completed_types for step in required_steps):
        return False
    if callback_required and not any(
        s.get("type") == "staff" and s.get("callback") == "reached" for s in completed_maps
    ):
        return False
    return True


def _merge_required_steps(existing: Sequence[str], fresh: Sequence[str]) -> list[str]:
    merged = list(existing)
    for step in fresh:
        if step not in merged:
            merged.append(step)
    return merged


async def _commit_finalization_tx(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    fresh_decision: PolicyDecision,
    now_epoch: int | None = None,
) -> tuple[dict[str, Any], str]:
    async with store.backend.transaction() as tx:
        row = await tx.select_one("approvals", where={"approval_id": approval_id})
        if row is None:
            msg = f"Approval {approval_id!r} not found"
            raise KeyError(msg)
        if row["status"] in TERMINAL_APPROVAL_STATUSES:
            return dict(row), "none"
        if is_approval_expired(row, now_epoch=now_epoch):
            await tx.update_rows(
                "approvals", where={"approval_id": approval_id}, values={"status": "expired"}
            )
            expired_row = await tx.select_one("approvals", where={"approval_id": approval_id})
            return dict(expired_row or row), "expired"

        if fresh_decision.stopped:
            await tx.update_rows(
                "approvals",
                where={"approval_id": approval_id},
                values={
                    "status": "rejected",
                    "reasons": list(fresh_decision.reasons),
                    "policy_hash": fresh_decision.policy_hash,
                },
            )
            stopped_row = await tx.select_one("approvals", where={"approval_id": approval_id})
            return dict(stopped_row or row), "stopped"

        merged_required = _merge_required_steps(
            list(row.get("required_steps") or []), fresh_decision.required_steps
        )
        merged_callback = bool(row.get("callback_required")) or fresh_decision.callback_required
        merged_reasons = list(
            dict.fromkeys([*(row.get("reasons") or []), *fresh_decision.reasons])
        )
        completed = list(row.get("completed_steps") or [])

        if not _steps_satisfied(
            merged_required, completed, callback_required=merged_callback
        ):
            await tx.update_rows(
                "approvals",
                where={"approval_id": approval_id},
                values={
                    "required_steps": merged_required,
                    "reasons": merged_reasons,
                    "callback_required": merged_callback,
                    "policy_hash": fresh_decision.policy_hash,
                },
            )
            escalated = await tx.select_one("approvals", where={"approval_id": approval_id})
            return dict(escalated or row), "escalated"

        token = issue_approval_token(
            aud=str(row["specialist"]),
            sub=str(row["customer_id"]),
            act=str(row["action"]),
            values=dict(row["values"]),
            steps=completed,
            policy_hash=fresh_decision.policy_hash,
            request_id=str(row["request_id"]),
            jti=approval_id,
        )
        await tx.update_rows(
            "approvals",
            where={"approval_id": approval_id},
            values={
                "status": "approved",
                "token": token,
                "required_steps": merged_required,
                "reasons": merged_reasons,
                "callback_required": merged_callback,
                "policy_hash": fresh_decision.policy_hash,
            },
        )
        updated = await tx.select_one("approvals", where={"approval_id": approval_id})
        return dict(updated or row), "issued"


async def _finalize_approval_if_ready(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    identity_token: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Re-evaluate fresh policy facts and TTL when steps complete, then issue the JWS token."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        msg = f"Approval {approval_id!r} not found"
        raise KeyError(msg)
    if row["status"] in TERMINAL_APPROVAL_STATUSES:
        return dict(row)
    if is_approval_expired(row, now_epoch=now_epoch):
        async with store.backend.transaction() as tx:
            fresh = await tx.select_one("approvals", where={"approval_id": approval_id})
            if fresh is not None and fresh["status"] == "pending":
                await tx.update_rows(
                    "approvals", where={"approval_id": approval_id}, values={"status": "expired"}
                )
            expired_row = await tx.select_one("approvals", where={"approval_id": approval_id})
            return dict(expired_row or row)

    required = list(row.get("required_steps") or [])
    completed = list(row.get("completed_steps") or [])
    if not _steps_satisfied(
        required, completed, callback_required=bool(row.get("callback_required"))
    ):
        return dict(row)

    # Fetch fresh Core facts outside any open DB transaction before issuing the token.
    fresh_facts = await store.resolve_policy_facts(
        action=str(row["action"]),
        customer_id=str(row["customer_id"]),
        values=dict(row["values"]),
        caller_facts=dict(row["values"]),
        identity_token=identity_token,
        request_id=str(row["request_id"]),
    )
    fresh_decision = store.policy.decide(
        str(row["action"]),
        fresh_facts,
        recent_otp_verified=False,
    )

    result, outcome = await _commit_finalization_tx(
        store, approval_id, fresh_decision=fresh_decision, now_epoch=now_epoch
    )
    if outcome in {"stopped", "escalated"}:
        await store.record_event(
            request_id=str(result["request_id"]),
            conversation_id=str(result["conversation_id"]),
            event_type="policy_decided",
            data=PolicyDecidedEventData(
                action=str(result["action"]),
                required_steps=list(result.get("required_steps") or []),
                stopped=outcome == "stopped",
                reasons=list(result.get("reasons") or []),
                callback_required=bool(result.get("callback_required")),
                disclosure=result.get("disclosure"),
            ),
        )
    elif outcome == "issued":
        await store.record_event(
            request_id=str(result["request_id"]),
            conversation_id=str(result["conversation_id"]),
            event_type="token_issued",
            data=TokenIssuedEventData(
                approval_id=approval_id,
                jti=approval_id,
                action=str(result["action"]),
                specialist=str(result["specialist"]),
                values_hash=str(result["values_hash"]),
            ),
        )
    return result


async def create_approval(
    store: ControlPlaneStore,
    *,
    request_id: str,
    conversation_id: str,
    customer_id: str,
    specialist: str,
    action: str,
    values: Mapping[str, Any],
    facts: Mapping[str, Any] | None = None,
    planned_actions: Sequence[str] | None = None,
    identity_token: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Create a pending approval bound to exact `values` after resolving Core policy facts."""
    resolved_facts = await store.resolve_policy_facts(
        action=action,
        customer_id=customer_id,
        values=values,
        caller_facts=facts,
        identity_token=identity_token,
        request_id=request_id,
    )
    reused_step = await has_valid_plan_otp_window(
        store,
        customer_id=customer_id,
        conversation_id=conversation_id,
        request_id=request_id,
        action=action,
        consume=True,
        now_epoch=now_epoch,
    )
    decision = store.policy.decide(
        action,
        resolved_facts,
        recent_otp_verified=reused_step is not None,
    )
    if decision.stopped:
        msg = f"Action {action!r} is stopped by policy: {decision.stop_reason}"
        raise ValueError(msg)

    approval_id = new_approval_id()
    vals_dict = dict(values)
    vals_hash = compute_values_hash(vals_dict)
    recorded_plan = [str(a) for a in (planned_actions or []) if str(a).strip()]

    initial_completed: list[dict[str, Any]] = []
    required_steps = list(decision.required_steps)
    if decision.reused_otp and reused_step is not None:
        required_steps.insert(1 if "consent" in required_steps else 0, "otp")
        initial_completed.append(dict(reused_step))

    await store.backend.insert_row(
        "approvals",
        {
            "approval_id": approval_id,
            "request_id": request_id,
            "conversation_id": conversation_id,
            "customer_id": customer_id,
            "specialist": specialist,
            "action": action,
            "values": vals_dict,
            "values_hash": vals_hash,
            "planned_actions": recorded_plan,
            "required_steps": required_steps,
            "completed_steps": initial_completed,
            "reasons": list(decision.reasons),
            "disclosure": decision.disclosure,
            "callback_required": decision.callback_required,
            "status": "pending",
            "otp_hmac": None,
            "otp_attempts": 0,
            "otp_expires_at": None,
            "token": None,
            "policy_hash": decision.policy_hash,
            "created_at": utc_now_iso(),
        },
    )
    await store.record_event(
        request_id=request_id,
        conversation_id=conversation_id,
        event_type="approval_requested",
        data=ApprovalRequestedEventData(
            approval_id=approval_id,
            action=action,
            specialist=specialist,
            required_steps=required_steps,
            reused_otp=decision.reused_otp,
            reasons=list(decision.reasons),
            values_hash=vals_hash,
        ),
    )
    finalized = await _finalize_approval_if_ready(
        store, approval_id, identity_token=identity_token, now_epoch=now_epoch
    )
    return sanitize_approval_row(finalized, include_token=False)


async def get_approval(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    include_token: bool = False,
) -> dict[str, Any] | None:
    """Fetch an approval row by ID without OTP material (token included only for orchestrator)."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        return None
    return sanitize_approval_row(row, include_token=include_token)


async def record_customer_consent(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    customer_id: str,
    decision: str = "approve",
    values_hash: str | None = None,
    identity_token: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Record customer consent on `approval_id` (`POST /approvals/{id}/consent`)."""
    recorded_consent = False
    expired_now = False
    row_req = ""
    row_conv = ""
    row_act = ""

    async with store.backend.transaction() as tx:
        row = await tx.select_one("approvals", where={"approval_id": approval_id})
        if row is None:
            msg = f"Approval {approval_id!r} not found"
            raise KeyError(msg)
        if row["customer_id"] != customer_id:
            msg = f"Customer {customer_id!r} does not own approval {approval_id!r}"
            raise PermissionError(msg)
        if row["status"] in {"locked", "rejected", "expired"}:
            msg = f"Approval is {row['status']}"
            raise ValueError(msg)
        if row["status"] == "pending" and is_approval_expired(row, now_epoch=now_epoch):
            await tx.update_rows(
                "approvals", where={"approval_id": approval_id}, values={"status": "expired"}
            )
            expired_now = True
        else:
            if values_hash is not None and not secrets.compare_digest(
                str(values_hash), str(row["values_hash"])
            ):
                msg = "Consent values_hash does not match approval values"
                raise ValueError(msg)

            if decision == "reject":
                await tx.update_rows(
                    "approvals",
                    where={"approval_id": approval_id},
                    values={"status": "rejected"},
                )
                updated = await tx.select_one("approvals", where={"approval_id": approval_id})
                return sanitize_approval_row(updated or row, include_token=False)

            completed = list(row.get("completed_steps") or [])
            if not any(s.get("type") == "consent" for s in completed):
                completed.append({"type": "consent", "at": utc_now_iso()})
                await tx.update_rows(
                    "approvals",
                    where={"approval_id": approval_id},
                    values={"completed_steps": completed},
                )
                recorded_consent = True
                row_req = str(row["request_id"])
                row_conv = str(row["conversation_id"])
                row_act = str(row["action"])

    if expired_now:
        msg = "Approval has expired"
        raise ValueError(msg)

    if recorded_consent:
        await store.record_event(
            request_id=row_req,
            conversation_id=row_conv,
            event_type="consent_given",
            actor_kind="customer",
            actor_id=customer_id,
            identity_token=identity_token,
            data=ConsentGivenEventData(approval_id=approval_id, action=row_act),
        )

    finalized = await _finalize_approval_if_ready(
        store, approval_id, identity_token=identity_token, now_epoch=now_epoch
    )
    return sanitize_approval_row(finalized, include_token=False)


record_consent = record_customer_consent
