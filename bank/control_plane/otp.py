"""One-time code (OTP) HMAC storage, atomic retry counter, lockout, and 10-min window (§5)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from pathlib import Path
from typing import Any

import yaml

from bank.common.events import (
    HandoffOpenedEventData,
    OtpFailedEventData,
    OtpLockedEventData,
    OtpSentEventData,
)
from bank.common.ids import new_handoff_id
from bank.common.keys import REPO_ROOT, load_otp_hmac_key
from bank.control_plane.store import ControlPlaneStore, utc_now_iso

DEFAULT_CUSTOMERS_PATH = REPO_ROOT / "config" / "customers.yaml"

_ACTION_LABELS: dict[str, tuple[str, str]] = {
    "address_change": ("an", "address change"),
    "close_account": ("an", "account closure"),
    "open_account": ("an", "account opening"),
    "replace_card": ("a", "card replacement"),
    "freeze_card": ("a", "card freeze"),
    "mail_hold": ("a", "mail hold"),
}


def _humanize_action(action: str) -> tuple[str, str]:
    clean = str(action or "").strip()
    if clean in _ACTION_LABELS:
        return _ACTION_LABELS[clean]
    label = clean.replace("_", " ") or "banking"
    art = "an" if label[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
    return art, label


def _lookup_customer_contact(
    customer_id: str,
    customers_path: Path | None = None,
) -> dict[str, str]:
    path = customers_path or DEFAULT_CUSTOMERS_PATH
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for cust in raw.get("customers") or []:
            if cust.get("customer_id") == customer_id:
                return {
                    "phone": str(cust.get("phone") or "555-0100"),
                    "email": str(cust.get("email") or "customer@example.com"),
                }
    return {"phone": "555-0100", "email": "customer@example.com"}


def generate_otp_code(digits: int = 6) -> str:
    """Generate a cryptographically random N-digit numeric code."""
    upper = 10**digits
    return f"{secrets.randbelow(upper):0{digits}d}"


def compute_otp_hmac(approval_id: str, code: str) -> str:
    """Compute HMAC-SHA256 of `(approval_id, code)` using `secrets/otp_hmac.key`."""
    secret = load_otp_hmac_key().encode("utf-8")
    msg = f"{approval_id}:{code.strip()}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


async def has_valid_plan_otp_window(
    store: ControlPlaneStore,
    *,
    customer_id: str,
    conversation_id: str | None = None,
    request_id: str | None = None,
    action: str | None = None,
    consume: bool = False,
    now_epoch: int | None = None,
) -> dict[str, Any] | None:
    """Return active OTP step if `action` was pre-recorded on `request_id` before verification."""
    if not action:
        return None
    now = now_epoch if now_epoch is not None else int(time.time())
    where: dict[str, Any] = {"customer_id": customer_id}
    if request_id is not None:
        where["request_id"] = request_id
    elif conversation_id is not None:
        where["conversation_id"] = conversation_id
    if consume:
        async with store.backend.transaction() as tx:
            rows = await tx.select_rows(
                "plan_otp_windows", where=where, order_by="id", descending=True
            )
            for row in rows:
                allowed = [str(a) for a in (row.get("allowed_actions") or [])]
                if int(row.get("expires_at_epoch") or 0) >= now and action in allowed:
                    remaining = list(allowed)
                    remaining.remove(action)
                    await tx.update_rows(
                        "plan_otp_windows",
                        where={"id": row["id"]},
                        values={"allowed_actions": remaining},
                    )
                    return dict(row["step_record"])
        return None

    rows = await store.backend.select_rows(
        "plan_otp_windows", where=where, order_by="id", descending=True
    )
    for row in rows:
        allowed = [str(a) for a in (row.get("allowed_actions") or [])]
        if int(row.get("expires_at_epoch") or 0) >= now and action in allowed:
            return dict(row["step_record"])
    return None


def _remaining_planned_actions(row: dict[str, Any]) -> list[str]:
    planned = [str(a) for a in (row.get("planned_actions") or []) if str(a).strip()]
    current_action = str(row.get("action") or "")
    if current_action not in planned:
        return []
    idx = planned.index(current_action)
    return [a for a in planned[idx + 1 :] if a != current_action]


async def send_approval_otp(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    customer_id: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Generate an OTP via `store.generate_otp`, store only its HMAC, and send SMS notice."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        msg = f"Approval {approval_id!r} not found"
        raise KeyError(msg)
    if customer_id is not None and row["customer_id"] != customer_id:
        msg = f"Customer {customer_id!r} does not own approval {approval_id!r}"
        raise PermissionError(msg)
    if row["status"] == "locked":
        msg = "Approval is locked due to maximum failed OTP attempts"
        raise ValueError(msg)

    from bank.control_plane.approvals import is_approval_expired

    now = now_epoch if now_epoch is not None else int(time.time())
    if row["status"] == "pending" and is_approval_expired(row, now_epoch=now):
        await store.backend.update_rows(
            "approvals", where={"approval_id": approval_id}, values={"status": "expired"}
        )
        msg = "Approval has expired"
        raise ValueError(msg)
    if row["status"] != "pending":
        msg = f"Approval is {row['status']}"
        raise ValueError(msg)
    ttl = int(store.policy.otp_config.get("ttl_seconds", 300))
    digits = int(store.policy.otp_config.get("digits", 6))
    max_attempts = int(store.policy.otp_config.get("attempts", 3))
    code = store.generate_otp(digits)
    code_hmac = compute_otp_hmac(approval_id, code)

    async with store.backend.transaction() as tx:
        fresh = await tx.select_one("approvals", where={"approval_id": approval_id})
        if fresh is None:
            msg = f"Approval {approval_id!r} not found"
            raise KeyError(msg)
        if fresh["status"] == "locked":
            msg = "Approval is locked due to maximum failed OTP attempts"
            raise ValueError(msg)
        await tx.update_rows(
            "approvals",
            where={"approval_id": approval_id},
            values={
                "otp_hmac": code_hmac,
                "otp_expires_at": now + ttl,
            },
        )
        rem = max(0, max_attempts - int(fresh.get("otp_attempts") or 0))

    contact = _lookup_customer_contact(str(row["customer_id"]), store.customers_path)
    phone_str = str(contact["phone"])
    last4_phone = phone_str[-4:] if len(phone_str) >= 4 else phone_str
    _, action_label = _humanize_action(str(row["action"]))
    await store.deliver_otp_sms(
        request_id=str(row["request_id"]),
        conversation_id=str(row["conversation_id"]),
        phone=phone_str,
        body=(
            f"Springfield Savings: Your verification code for {action_label} is {code}. "
            "Never share this code with anyone, including bank staff."
        ),
    )
    await store.send_notice(
        request_id=str(row["request_id"]),
        customer_id=str(row["customer_id"]),
        channel="sms",
        destination=phone_str,
        subject="Springfield Savings Verification Code",
        body=f"Verification code sent to phone ending {last4_phone} for {action_label}.",
    )
    await store.record_event(
        request_id=str(row["request_id"]),
        conversation_id=str(row["conversation_id"]),
        event_type="otp_sent",
        data=OtpSentEventData(approval_id=approval_id, action=str(row["action"])),
    )
    return {
        "approval_id": approval_id,
        "sent": True,
        "reused": False,
        "expires_at": now + ttl,
        "remaining_attempts": rem,
    }


async def verify_approval_otp(
    store: ControlPlaneStore,
    approval_id: str,
    code: str,
    *,
    customer_id: str,
    identity_token: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Verify a customer-submitted OTP with ownership check and atomic 3-attempt lockout."""
    max_attempts = int(store.policy.otp_config.get("attempts", 3))
    window_minutes = int(store.policy.otp_config.get("valid_for_plan_minutes", 10))
    now = now_epoch if now_epoch is not None else int(time.time())
    submitted = str(code or "").strip()
    submitted_hmac = compute_otp_hmac(approval_id, submitted)

    outcome_kind = ""
    attempts = 0
    tries_left = 0
    handoff_row: dict[str, Any] | None = None
    row_snapshot: dict[str, Any] = {}

    from bank.control_plane.approvals import (
        _finalize_approval_if_ready,
        is_approval_expired,
        sanitize_approval_row,
    )

    async with store.backend.transaction() as tx:
        row = await tx.select_one("approvals", where={"approval_id": approval_id})
        if row is None:
            msg = f"Approval {approval_id!r} not found"
            raise KeyError(msg)
        if row["customer_id"] != customer_id:
            msg = f"Customer {customer_id!r} does not own approval {approval_id!r}"
            raise PermissionError(msg)

        row_snapshot = dict(row)
        if row["status"] == "locked":
            outcome_kind = "already_locked"
        elif row["status"] == "expired" or (
            row["status"] == "pending" and is_approval_expired(row, now_epoch=now)
        ):
            if row["status"] == "pending":
                await tx.update_rows(
                    "approvals", where={"approval_id": approval_id}, values={"status": "expired"}
                )
            tries_left = 0
            outcome_kind = "expired"
        else:
            expires_at = row.get("otp_expires_at")
            if expires_at is not None and now > int(expires_at):
                tries_left = max(0, max_attempts - int(row.get("otp_attempts") or 0))
                outcome_kind = "expired"
            else:
                expected_hmac = str(row.get("otp_hmac") or "")
                if expected_hmac and secrets.compare_digest(submitted_hmac, expected_hmac):
                    at_iso = utc_now_iso()
                    completed = list(row.get("completed_steps") or [])
                    step_rec = {"type": "otp", "at": at_iso}
                    if not any(s.get("type") == "otp" for s in completed):
                        completed.append(step_rec)
                    await tx.update_rows(
                        "approvals",
                        where={"approval_id": approval_id},
                        values={"completed_steps": completed},
                    )
                    allowed_actions = _remaining_planned_actions(row)
                    if allowed_actions:
                        await tx.insert_row(
                            "plan_otp_windows",
                            {
                                "customer_id": row["customer_id"],
                                "conversation_id": row["conversation_id"],
                                "request_id": row["request_id"],
                                "allowed_actions": allowed_actions,
                                "verified_at_epoch": now,
                                "expires_at_epoch": now + window_minutes * 60,
                                "step_record": step_rec,
                            },
                        )
                    tries_left = max_attempts - int(row.get("otp_attempts") or 0)
                    outcome_kind = "verified"
                else:
                    attempts = int(row.get("otp_attempts") or 0) + 1
                    tries_left = max(0, max_attempts - attempts)
                    if attempts < max_attempts:
                        await tx.update_rows(
                            "approvals",
                            where={"approval_id": approval_id},
                            values={"otp_attempts": attempts},
                        )
                        outcome_kind = "retry"
                    else:
                        await tx.update_rows(
                            "approvals",
                            where={"approval_id": approval_id},
                            values={"otp_attempts": attempts, "status": "locked"},
                        )
                        handoff_id = new_handoff_id()
                        handoff_row = await tx.insert_row(
                            "handoffs",
                            {
                                "handoff_id": handoff_id,
                                "request_id": row["request_id"],
                                "conversation_id": row["conversation_id"],
                                "customer_id": row["customer_id"],
                                "tag": "possible_takeover",
                                "summary": f"3 failed OTP attempts on {row['action']}",
                                "details": {
                                    "approval_id": approval_id,
                                    "action": row["action"],
                                },
                                "status": "open",
                                "created_at": utc_now_iso(),
                            },
                        )
                        outcome_kind = "locked_now"

    if outcome_kind == "already_locked":
        return {
            "approval_id": approval_id,
            "verified": False,
            "locked": True,
            "status": "locked",
            "tries_left": 0,
            "remaining_attempts": 0,
            "message": (
                "Verification locked after 3 failed attempts. A specialist has been notified."
            ),
        }

    if outcome_kind == "expired":
        return {
            "approval_id": approval_id,
            "verified": False,
            "locked": False,
            "status": "expired",
            "tries_left": tries_left,
            "remaining_attempts": tries_left,
            "message": "That verification code has expired. Please request a new code.",
        }

    if outcome_kind == "verified":
        finalized = await _finalize_approval_if_ready(
            store, approval_id, identity_token=identity_token, now_epoch=now
        )
        safe_appr = sanitize_approval_row(finalized, include_token=False)
        return {
            "approval_id": approval_id,
            "verified": True,
            "locked": False,
            "status": "ok",
            "tries_left": tries_left,
            "remaining_attempts": tries_left,
            "approval": safe_appr,
            "approval_status": safe_appr["status"],
            "message": "Verification code accepted.",
        }

    if outcome_kind == "retry":
        await store.record_event(
            request_id=str(row_snapshot["request_id"]),
            conversation_id=str(row_snapshot["conversation_id"]),
            event_type="otp_failed",
            actor_kind="customer",
            actor_id=customer_id,
            identity_token=identity_token,
            data=OtpFailedEventData(
                approval_id=approval_id,
                attempt=attempts,
                tries_left=tries_left,
            ),
        )
        plural = "try" if tries_left == 1 else "tries"
        return {
            "approval_id": approval_id,
            "verified": False,
            "locked": False,
            "status": "retry",
            "tries_left": tries_left,
            "remaining_attempts": tries_left,
            "message": f"That code didn't match. {tries_left} {plural} left.",
        }

    contact = _lookup_customer_contact(str(row_snapshot["customer_id"]), store.customers_path)
    art, action_label = _humanize_action(str(row_snapshot["action"]))
    alert_body = (
        f"Security alert: 3 unsuccessful verification code attempts blocked {art} "
        f"{action_label} request on your Springfield Savings profile."
    )
    await store.send_notice(
        request_id=str(row_snapshot["request_id"]),
        customer_id=str(row_snapshot["customer_id"]),
        channel="sms",
        destination=contact["phone"],
        subject="Springfield Savings Security Alert",
        body=alert_body,
    )
    await store.send_notice(
        request_id=str(row_snapshot["request_id"]),
        customer_id=str(row_snapshot["customer_id"]),
        channel="email",
        destination=contact["email"],
        subject="Springfield Savings Security Alert",
        body=alert_body,
    )
    hoff_id = str((handoff_row or {}).get("handoff_id") or "")
    await store.record_event(
        request_id=str(row_snapshot["request_id"]),
        conversation_id=str(row_snapshot["conversation_id"]),
        event_type="handoff_opened",
        data=HandoffOpenedEventData(
            handoff_id=hoff_id,
            tag="possible_takeover",
            approval_id=approval_id,
        ),
    )
    await store.record_event(
        request_id=str(row_snapshot["request_id"]),
        conversation_id=str(row_snapshot["conversation_id"]),
        event_type="otp_locked",
        data=OtpLockedEventData(
            approval_id=approval_id,
            attempts=attempts,
            handoff_id=hoff_id,
        ),
    )
    return {
        "approval_id": approval_id,
        "verified": False,
        "locked": True,
        "status": "locked",
        "tries_left": 0,
        "remaining_attempts": 0,
        "handoff_id": hoff_id,
        "handoff": handoff_row,
        "message": "Too many incorrect codes. For your security, this request has been stopped.",
    }
