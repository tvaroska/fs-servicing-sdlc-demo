"""One-time code (OTP) generation, retry counter, lockout, and 10-minute plan window (§5)."""

from __future__ import annotations

import secrets
import time
from pathlib import Path
from typing import Any

import yaml

from bank.common.ids import new_handoff_id
from bank.common.keys import REPO_ROOT
from bank.control_plane.store import ControlPlaneStore, utc_now_iso

DEFAULT_CUSTOMERS_PATH = REPO_ROOT / "config" / "customers.yaml"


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


async def has_valid_plan_otp_window(
    store: ControlPlaneStore,
    *,
    customer_id: str,
    conversation_id: str,
    now_epoch: int | None = None,
) -> dict[str, Any] | None:
    """Return the active step-up OTP record if `customer_id` verified an OTP within 10 minutes."""
    now = now_epoch if now_epoch is not None else int(time.time())
    rows = await store.backend.select_rows(
        "plan_otp_windows",
        where={"customer_id": customer_id, "conversation_id": conversation_id},
        order_by="id",
        descending=True,
    )
    for row in rows:
        if int(row.get("expires_at_epoch") or 0) >= now:
            return dict(row["step_record"])
    return None


async def send_approval_otp(
    store: ControlPlaneStore,
    approval_id: str,
    *,
    fixed_code: str | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Generate and send a 6-digit one-time code to the customer's phone on file."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        msg = f"Approval {approval_id!r} not found"
        raise KeyError(msg)
    if row["status"] == "locked":
        msg = "Approval is locked due to maximum failed OTP attempts"
        raise ValueError(msg)

    now = now_epoch if now_epoch is not None else int(time.time())
    ttl = int(store.policy.otp_config.get("ttl_seconds", 300))
    digits = int(store.policy.otp_config.get("digits", 6))
    code = fixed_code or generate_otp_code(digits)

    await store.backend.update_rows(
        "approvals",
        where={"approval_id": approval_id},
        values={
            "otp_code": code,
            "otp_expires_at": now + ttl,
        },
    )

    contact = _lookup_customer_contact(str(row["customer_id"]), store.customers_path)
    await store.send_notice(
        request_id=str(row["request_id"]),
        customer_id=str(row["customer_id"]),
        channel="sms",
        destination=contact["phone"],
        subject="Springfield Savings Verification Code",
        body=f"Your Springfield Savings verification code for {row['action']} is {code}.",
    )
    await store.record_event(
        request_id=str(row["request_id"]),
        conversation_id=str(row["conversation_id"]),
        event_type="otp_sent",
        actor_kind="service",
        actor_id="control_plane",
        data={"approval_id": approval_id, "action": row["action"]},
    )
    return {
        "approval_id": approval_id,
        "sent": True,
        "expires_at": now + ttl,
        "demo_code": code,
    }


async def verify_approval_otp(
    store: ControlPlaneStore,
    approval_id: str,
    code: str,
    *,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Verify a customer-submitted one-time code with 3-attempt lockout (`Build Plan §5`)."""
    row = await store.backend.select_one("approvals", where={"approval_id": approval_id})
    if row is None:
        msg = f"Approval {approval_id!r} not found"
        raise KeyError(msg)

    max_attempts = int(store.policy.otp_config.get("attempts", 3))
    if row["status"] == "locked":
        return {
            "verified": False,
            "status": "locked",
            "tries_left": 0,
            "message": (
                "Verification locked after 3 failed attempts. A specialist has been notified."
            ),
        }

    now = now_epoch if now_epoch is not None else int(time.time())
    expires_at = row.get("otp_expires_at")
    if expires_at is not None and now > int(expires_at):
        return {
            "verified": False,
            "status": "expired",
            "tries_left": max(0, max_attempts - int(row.get("otp_attempts") or 0)),
            "message": "That verification code has expired. Please request a new code.",
        }

    expected_code = str(row.get("otp_code") or "")
    submitted = str(code or "").strip()

    if expected_code and submitted == expected_code:
        at_iso = utc_now_iso()
        completed = list(row.get("completed_steps") or [])
        step_rec = {"type": "otp", "at": at_iso}
        if not any(s.get("type") == "otp" for s in completed):
            completed.append(step_rec)

        await store.backend.update_rows(
            "approvals",
            where={"approval_id": approval_id},
            values={"completed_steps": completed},
        )

        window_minutes = int(store.policy.otp_config.get("valid_for_plan_minutes", 10))
        await store.backend.insert_row(
            "plan_otp_windows",
            {
                "customer_id": row["customer_id"],
                "conversation_id": row["conversation_id"],
                "verified_at_epoch": now,
                "expires_at_epoch": now + window_minutes * 60,
                "step_record": step_rec,
            },
        )
        return {
            "verified": True,
            "status": "ok",
            "tries_left": max_attempts - int(row.get("otp_attempts") or 0),
            "message": "Verification code accepted.",
        }

    attempts = int(row.get("otp_attempts") or 0) + 1
    tries_left = max(0, max_attempts - attempts)
    if attempts < max_attempts:
        await store.backend.update_rows(
            "approvals",
            where={"approval_id": approval_id},
            values={"otp_attempts": attempts},
        )
        await store.record_event(
            request_id=str(row["request_id"]),
            conversation_id=str(row["conversation_id"]),
            event_type="otp_failed",
            actor_kind="customer",
            actor_id=str(row["customer_id"]),
            data={
                "approval_id": approval_id,
                "attempt": attempts,
                "tries_left": tries_left,
            },
        )
        plural = "try" if tries_left == 1 else "tries"
        return {
            "verified": False,
            "status": "retry",
            "tries_left": tries_left,
            "message": f"That code didn't match. {tries_left} {plural} left.",
        }

    # 3rd miss -> lock approval, notify phone & email, open takeover handoff, log otp_locked
    await store.backend.update_rows(
        "approvals",
        where={"approval_id": approval_id},
        values={"otp_attempts": attempts, "status": "locked"},
    )
    contact = _lookup_customer_contact(str(row["customer_id"]), store.customers_path)
    alert_body = (
        f"Security alert: 3 unsuccessful verification code attempts blocked a {row['action']} "
        "request on your Springfield Savings profile."
    )
    await store.send_notice(
        request_id=str(row["request_id"]),
        customer_id=str(row["customer_id"]),
        channel="sms",
        destination=contact["phone"],
        subject="Springfield Savings Security Alert",
        body=alert_body,
    )
    await store.send_notice(
        request_id=str(row["request_id"]),
        customer_id=str(row["customer_id"]),
        channel="email",
        destination=contact["email"],
        subject="Springfield Savings Security Alert",
        body=alert_body,
    )

    handoff_id = new_handoff_id()
    await store.backend.insert_row(
        "handoffs",
        {
            "handoff_id": handoff_id,
            "request_id": row["request_id"],
            "conversation_id": row["conversation_id"],
            "customer_id": row["customer_id"],
            "tag": "possible_takeover",
            "summary": f"3 failed OTP attempts on {row['action']}",
            "details": {"approval_id": approval_id, "action": row["action"]},
            "status": "open",
            "created_at": utc_now_iso(),
        },
    )
    await store.record_event(
        request_id=str(row["request_id"]),
        conversation_id=str(row["conversation_id"]),
        event_type="handoff_opened",
        actor_kind="service",
        actor_id="control_plane",
        data={
            "handoff_id": handoff_id,
            "tag": "possible_takeover",
            "approval_id": approval_id,
        },
    )
    await store.record_event(
        request_id=str(row["request_id"]),
        conversation_id=str(row["conversation_id"]),
        event_type="otp_locked",
        actor_kind="service",
        actor_id="control_plane",
        data={
            "approval_id": approval_id,
            "attempts": attempts,
            "handoff_id": handoff_id,
        },
    )
    return {
        "verified": False,
        "status": "locked",
        "tries_left": 0,
        "handoff_id": handoff_id,
        "message": "Too many incorrect codes. For your security, this request has been stopped.",
    }
