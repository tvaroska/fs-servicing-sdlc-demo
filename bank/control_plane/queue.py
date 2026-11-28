"""Staff queue: call-back gate (`Log the call-back first.`), staff decisions, handoffs."""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from bank.common.events import (
    AuditEventType,
    BlockedAttemptEventData,
    HandoffOpenedEventData,
    StaffCallbackEventData,
    StaffDecisionEventData,
)
from bank.common.ids import new_handoff_id
from bank.common.keys import REPO_ROOT
from bank.control_plane.approvals import (
    _finalize_approval_if_ready,
    is_approval_expired,
    sanitize_approval_row,
)
from bank.control_plane.store import ControlPlaneStore, utc_now_iso

CALLBACK_WINDOW_SECONDS = 30 * 60
DEFAULT_CUSTOMERS_PATH = REPO_ROOT / "config" / "customers.yaml"


def _load_customer_directory(customers_path: Path | None = None) -> dict[str, dict[str, str]]:
    path = customers_path or DEFAULT_CUSTOMERS_PATH
    directory: dict[str, dict[str, str]] = {}
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for cust in raw.get("customers") or []:
            cid = str(cust.get("customer_id") or "")
            if cid:
                directory[cid] = {
                    "full_name": str(cust.get("full_name") or cid),
                    "phone": str(cust.get("phone") or "555-0100"),
                    "email": str(cust.get("email") or ""),
                }
    return directory


VALID_HANDOFF_TAGS: frozenset[str] = frozenset(
    {
        "handoff",
        "customer_requested",
        "complaint",
        "possible_takeover",
        "fraud_case",
        "vendor_unavailable",
        "sanctions_review",
    }
)


async def list_staff_queue(store: ControlPlaneStore) -> dict[str, Any]:
    """Return pending staff approvals (redacting tokens/OTP) and open handoffs (`GET /queue`)."""
    cust_dir = _load_customer_directory(store.customers_path)
    all_approvals = await store.backend.select_rows("approvals", order_by="created_at")
    staff_approvals: list[dict[str, Any]] = []
    for appr in all_approvals:
        req_steps = list(appr.get("required_steps") or [])
        if "staff" not in req_steps:
            continue
        callbacks = await store.backend.select_rows(
            "staff_callbacks",
            where={"approval_id": appr["approval_id"]},
            order_by="id",
        )
        safe_appr = sanitize_approval_row(appr, include_token=False)
        cid = str(safe_appr.get("customer_id") or "")
        cinfo = cust_dir.get(cid, {})
        staff_approvals.append(
            {
                **safe_appr,
                "customer_name": cinfo.get("full_name") or cid,
                "customer_phone": cinfo.get("phone") or "555-0100",
                "callbacks": callbacks,
            }
        )

    raw_handoffs = await store.backend.select_rows("handoffs", order_by="created_at")
    handoffs: list[dict[str, Any]] = []
    for h in raw_handoffs:
        cid = str(h.get("customer_id") or "")
        cinfo = cust_dir.get(cid, {})
        handoffs.append(
            {
                **h,
                "customer_name": cinfo.get("full_name") or cid,
                "customer_phone": cinfo.get("phone") or "555-0100",
            }
        )
    return {
        "approvals": staff_approvals,
        "handoffs": handoffs,
    }


async def log_staff_callback(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    staff_id: str,
    outcome: str,
    notes: str | None = None,
    identity_token: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Record a staff phone call-back for `approval_id` (`POST /queue/{id}/callback`)."""
    appr = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if appr is None:
        msg = f"Approval {approval_id!r} not found"
        raise KeyError(msg)

    now = now_epoch if now_epoch is not None else int(time.time())
    at_iso = utc_now_iso()
    row = await store.backend.insert_row(
        "staff_callbacks",
        {
            "approval_id": approval_id,
            "staff_id": staff_id,
            "outcome": outcome,
            "notes": notes or "",
            "logged_at_epoch": now,
            "logged_at": at_iso,
        },
    )
    await store.record_event(
        request_id=str(appr["request_id"]),
        conversation_id=str(appr["conversation_id"]),
        event_type="staff_callback_logged",
        actor_kind="staff",
        actor_id=staff_id,
        identity_token=identity_token,
        data=StaffCallbackEventData(
            approval_id=approval_id,
            outcome=outcome,
        ),
    )
    return row


async def record_staff_decision(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    staff_id: str,
    decision: str,
    reason: str | None = None,
    identity_token: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Record a staff approval/rejection atomically, enforcing the 30-min `reached` call-back."""
    now = now_epoch if now_epoch is not None else int(time.time())
    if decision not in {"approve", "reject"}:
        msg = f"Unsupported staff decision: {decision!r}"
        raise ValueError(msg)

    expired_now = False
    callback_missing = False
    callback_outcome: str | None = None
    updated_row: dict[str, Any] = {}
    req_id = ""
    conv_id = ""

    async with store.backend.transaction() as tx:
        appr = await tx.select_one("approvals", where={"approval_id": approval_id})
        if appr is None:
            msg = f"Approval {approval_id!r} not found"
            raise KeyError(msg)
        req_id = str(appr["request_id"])
        conv_id = str(appr["conversation_id"])
        if appr["status"] in {"locked", "rejected", "expired"}:
            msg = f"Approval is {appr['status']}"
            raise ValueError(msg)

        if appr["status"] == "pending" and is_approval_expired(appr, now_epoch=now):
            await tx.update_rows(
                "approvals", where={"approval_id": approval_id}, values={"status": "expired"}
            )
            expired_now = True
        elif decision == "approve" and appr.get("callback_required"):
            callbacks = await tx.select_rows(
                "staff_callbacks",
                where={"approval_id": approval_id, "staff_id": staff_id},
                order_by="id",
                descending=True,
            )
            recent_reached = [
                cb
                for cb in callbacks
                if cb.get("outcome") == "reached"
                and (now - int(cb.get("logged_at_epoch") or 0)) <= CALLBACK_WINDOW_SECONDS
            ]
            if not recent_reached:
                callback_missing = True
            else:
                callback_outcome = "reached"

        if not expired_now and not callback_missing:
            if decision == "reject":
                await tx.update_rows(
                    "approvals",
                    where={"approval_id": approval_id},
                    values={"status": "rejected"},
                )
                updated_row = dict(
                    await tx.select_one("approvals", where={"approval_id": approval_id}) or appr
                )
            else:
                completed = list(appr.get("completed_steps") or [])
                if not any(s.get("type") == "staff" for s in completed):
                    step_entry: dict[str, Any] = {
                        "type": "staff",
                        "by": staff_id,
                        "at": utc_now_iso(),
                    }
                    if callback_outcome:
                        step_entry["callback"] = callback_outcome
                    completed.append(step_entry)
                    await tx.update_rows(
                        "approvals",
                        where={"approval_id": approval_id},
                        values={"completed_steps": completed},
                    )
                updated_row = dict(
                    await tx.select_one("approvals", where={"approval_id": approval_id}) or appr
                )

    if expired_now:
        msg = "Approval has expired"
        raise ValueError(msg)
    if callback_missing:
        await store.record_event(
            request_id=req_id,
            conversation_id=conv_id,
            event_type="blocked_attempt",
            actor_kind="staff",
            actor_id=staff_id,
            identity_token=identity_token,
            data=BlockedAttemptEventData(
                approval_id=approval_id,
                reason="approve_before_callback",
            ),
        )
        msg = "Log the call-back first."
        raise ValueError(msg)

    if decision == "reject":
        await store.record_event(
            request_id=req_id,
            conversation_id=conv_id,
            event_type="staff_decision",
            actor_kind="staff",
            actor_id=staff_id,
            identity_token=identity_token,
            data=StaffDecisionEventData(
                approval_id=approval_id,
                decision="reject",
                reason=reason or "",
            ),
        )
        return sanitize_approval_row(updated_row, include_token=False)

    await store.record_event(
        request_id=req_id,
        conversation_id=conv_id,
        event_type="staff_decision",
        actor_kind="staff",
        actor_id=staff_id,
        identity_token=identity_token,
        data=StaffDecisionEventData(
            approval_id=approval_id,
            decision="approve",
            callback=callback_outcome,
        ),
    )
    finalized = await _finalize_approval_if_ready(
        store, approval_id, identity_token=identity_token, now_epoch=now
    )
    return sanitize_approval_row(finalized, include_token=False)


async def create_handoff(
    store: ControlPlaneStore,
    *,
    request_id: str,
    conversation_id: str,
    customer_id: str,
    tag: str,
    summary: str,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Open a staff handoff item (`POST /handoffs`, Build Plan §3.2)."""
    if tag not in VALID_HANDOFF_TAGS:
        msg = f"Unsupported handoff tag {tag!r} (expected one of {sorted(VALID_HANDOFF_TAGS)})"
        raise ValueError(msg)

    handoff_id = new_handoff_id()
    row = await store.backend.insert_row(
        "handoffs",
        {
            "handoff_id": handoff_id,
            "request_id": request_id,
            "conversation_id": conversation_id,
            "customer_id": customer_id,
            "tag": tag,
            "summary": summary,
            "details": dict(details or {}),
            "status": "open",
            "created_at": utc_now_iso(),
        },
    )
    event_type: AuditEventType = "fraud_case_opened" if tag == "fraud_case" else "handoff_opened"
    await store.record_event(
        request_id=request_id,
        conversation_id=conversation_id,
        event_type=event_type,
        data=HandoffOpenedEventData(
            handoff_id=handoff_id,
            tag=tag,
            customer_id=customer_id,
            summary=summary,
        ),
    )
    return row
