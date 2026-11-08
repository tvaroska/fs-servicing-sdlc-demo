"""Approval creation, consent recording, and Ed25519 approval token issuance (Build Plan §3.2)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bank.common.approval import compute_values_hash, issue_approval_token
from bank.common.ids import new_approval_id
from bank.control_plane.otp import has_valid_plan_otp_window
from bank.control_plane.store import ControlPlaneStore, utc_now_iso


async def _finalize_approval_if_ready(
    store: ControlPlaneStore,
    approval_id: str,
) -> dict[str, Any]:
    """Check if all `required_steps` are present in `completed_steps`, and issue the JWS token."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        msg = f"Approval {approval_id!r} not found"
        raise KeyError(msg)
    if row["status"] in {"approved", "rejected", "locked"}:
        return dict(row)

    required = list(row.get("required_steps") or [])
    completed = list(row.get("completed_steps") or [])
    completed_types = {str(s.get("type")) for s in completed if isinstance(s, Mapping)}

    if all(req_step in completed_types for req_step in required):
        token = issue_approval_token(
            aud=str(row["specialist"]),
            sub=str(row["customer_id"]),
            act=str(row["action"]),
            values=dict(row["values"]),
            steps=completed,
            policy_hash=str(row["policy_hash"]),
            request_id=str(row["request_id"]),
            jti=approval_id,
        )
        await store.backend.update_rows(
            "approvals",
            where={"approval_id": approval_id},
            values={"status": "approved", "token": token},
        )
        await store.record_event(
            request_id=str(row["request_id"]),
            conversation_id=str(row["conversation_id"]),
            event_type="token_issued",
            actor_kind="service",
            actor_id="control_plane",
            data={
                "approval_id": approval_id,
                "jti": approval_id,
                "action": row["action"],
                "specialist": row["specialist"],
                "values_hash": row["values_hash"],
            },
        )
        updated = await store.backend.select_one("approvals", where={"approval_id": approval_id})
        return dict(updated or row)
    return dict(row)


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
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Create a pending approval bound to exact `values` and evaluate `policy.yaml`."""
    reused_step = await has_valid_plan_otp_window(
        store,
        customer_id=customer_id,
        conversation_id=conversation_id,
        now_epoch=now_epoch,
    )
    decision = store.policy.decide(
        action,
        facts,
        recent_otp_verified=reused_step is not None,
    )
    if decision.stopped:
        msg = f"Action {action!r} is stopped by policy: {decision.stop_reason}"
        raise ValueError(msg)

    approval_id = new_approval_id()
    vals_dict = dict(values)
    vals_hash = compute_values_hash(vals_dict)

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
            "required_steps": required_steps,
            "completed_steps": initial_completed,
            "reasons": list(decision.reasons),
            "disclosure": decision.disclosure,
            "callback_required": decision.callback_required,
            "status": "pending",
            "otp_code": None,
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
        actor_kind="service",
        actor_id="control_plane",
        data={
            "approval_id": approval_id,
            "action": action,
            "specialist": specialist,
            "required_steps": required_steps,
            "reused_otp": decision.reused_otp,
            "reasons": list(decision.reasons),
            "values_hash": vals_hash,
        },
    )
    return await _finalize_approval_if_ready(store, approval_id)


async def get_approval(
    store: ControlPlaneStore,
    approval_id: str,
) -> dict[str, Any] | None:
    """Fetch an approval row by ID without exposing `otp_code`."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        return None
    result = dict(row)
    result.pop("otp_code", None)
    return result


async def record_customer_consent(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    customer_id: str,
    decision: str = "approve",
) -> dict[str, Any]:
    """Record customer consent on `approval_id` (`POST /approvals/{id}/consent`)."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        msg = f"Approval {approval_id!r} not found"
        raise KeyError(msg)
    if row["customer_id"] != customer_id:
        msg = f"Customer {customer_id!r} does not own approval {approval_id!r}"
        raise PermissionError(msg)
    if row["status"] == "locked":
        msg = "Approval is locked"
        raise ValueError(msg)

    if decision == "reject":
        await store.backend.update_rows(
            "approvals",
            where={"approval_id": approval_id},
            values={"status": "rejected"},
        )
        updated = await store.backend.select_one("approvals", where={"approval_id": approval_id})
        return dict(updated or row)

    completed = list(row.get("completed_steps") or [])
    if not any(s.get("type") == "consent" for s in completed):
        completed.append({"type": "consent", "at": utc_now_iso()})
        await store.backend.update_rows(
            "approvals",
            where={"approval_id": approval_id},
            values={"completed_steps": completed},
        )
        await store.record_event(
            request_id=str(row["request_id"]),
            conversation_id=str(row["conversation_id"]),
            event_type="consent_given",
            actor_kind="customer",
            actor_id=customer_id,
            data={"approval_id": approval_id, "action": row["action"]},
        )

    return await _finalize_approval_if_ready(store, approval_id)


record_consent = record_customer_consent
