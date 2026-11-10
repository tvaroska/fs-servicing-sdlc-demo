"""Approval creation, consent recording, and Ed25519 approval token issuance (Pass E1)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bank.common.approval import compute_values_hash, issue_approval_token
from bank.common.events import (
    ApprovalRequestedEventData,
    ConsentGivenEventData,
    TokenIssuedEventData,
)
from bank.common.ids import new_approval_id
from bank.control_plane.otp import has_valid_plan_otp_window
from bank.control_plane.store import ControlPlaneStore, utc_now_iso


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


async def _finalize_approval_if_ready(
    store: ControlPlaneStore,
    approval_id: str,
) -> dict[str, Any]:
    """Check if all `required_steps` are present in `completed_steps`, and issue the JWS token."""
    issued_now = False
    values_hash = ""
    action = ""
    specialist = ""
    req_id = ""
    conv_id = ""

    async with store.backend.transaction() as tx:
        row = await tx.select_one("approvals", where={"approval_id": approval_id})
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
            await tx.update_rows(
                "approvals",
                where={"approval_id": approval_id},
                values={"status": "approved", "token": token},
            )
            issued_now = True
            values_hash = str(row["values_hash"])
            action = str(row["action"])
            specialist = str(row["specialist"])
            req_id = str(row["request_id"])
            conv_id = str(row["conversation_id"])
            updated = await tx.select_one("approvals", where={"approval_id": approval_id})
            result = dict(updated or row)
        else:
            result = dict(row)

    if issued_now:
        await store.record_event(
            request_id=req_id,
            conversation_id=conv_id,
            event_type="token_issued",
            data=TokenIssuedEventData(
                approval_id=approval_id,
                jti=approval_id,
                action=action,
                specialist=specialist,
                values_hash=values_hash,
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
    finalized = await _finalize_approval_if_ready(store, approval_id)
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
    identity_token: str | None = None,
) -> dict[str, Any]:
    """Record customer consent on `approval_id` (`POST /approvals/{id}/consent`)."""
    recorded_consent = False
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
        if row["status"] == "locked":
            msg = "Approval is locked"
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

    finalized = await _finalize_approval_if_ready(store, approval_id)
    return sanitize_approval_row(finalized, include_token=False)


record_consent = record_customer_consent
