"""Plain Python business logic for the Mail Hold specialist (`:8202`, Build Plan §5.2)."""

from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Any

import httpx

from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import load_agent_keys
from bank.common.servicing import ServiceResult, ServicingPayload

DEFAULT_CORE_URL = "http://localhost:8020"


def _resolve_dates(values: dict[str, Any]) -> tuple[str, str, int] | ServiceResult:
    raw_start = values.get("start_date")
    raw_end = values.get("end_date")
    raw_days = values.get("days")

    if not isinstance(raw_start, str) or not raw_start.strip():
        return ServiceResult(
            status="refused",
            code="missing_start_date",
            errors=["start_date (YYYY-MM-DD) is required"],
        )
    try:
        start_dt = date.fromisoformat(raw_start.strip())
    except ValueError:
        return ServiceResult(
            status="refused",
            code="invalid_date",
            errors=[f"start_date must be a valid ISO-8601 date (YYYY-MM-DD), got {raw_start!r}"],
        )

    if isinstance(raw_end, str) and raw_end.strip():
        try:
            end_dt = date.fromisoformat(raw_end.strip())
        except ValueError:
            return ServiceResult(
                status="refused",
                code="invalid_date",
                errors=[f"end_date must be a valid ISO-8601 date (YYYY-MM-DD), got {raw_end!r}"],
            )
    elif raw_days is not None and not isinstance(raw_days, bool):
        try:
            days_int = int(raw_days)
        except (TypeError, ValueError):
            return ServiceResult(
                status="refused",
                code="invalid_hold_duration",
                errors=["days must be an integer between 1 and 90"],
            )
        end_dt = start_dt + timedelta(days=days_int)
    else:
        return ServiceResult(
            status="refused",
            code="missing_end_date",
            errors=["end_date (YYYY-MM-DD) is required"],
        )

    days = (end_dt - start_dt).days
    if days < 1:
        return ServiceResult(
            status="refused",
            code="invalid_hold_duration",
            errors=["Mail hold end_date must be at least 1 day after start_date"],
        )
    if days > 90:
        return ServiceResult(
            status="refused",
            code="hold_exceeds_max_days",
            errors=[f"Mail hold duration ({days} days) cannot exceed 90 days"],
        )
    return start_dt.isoformat(), end_dt.isoformat(), days


async def handle_mail_hold(
    payload: ServicingPayload,
    meta: dict[str, Any],
    *,
    core_client: httpx.AsyncClient | None = None,
    core_url: str | None = None,
) -> ServiceResult:
    """Handle `prepare` and `execute` for `mail_hold` (1-90 days, no step-up approval needed)."""
    resolved = _resolve_dates(payload.values)
    if isinstance(resolved, ServiceResult):
        return resolved
    start_date, end_date, days = resolved

    canonical_values = {"start_date": start_date, "end_date": end_date}
    if payload.mode == "prepare":
        return ServiceResult(
            status="ready",
            values=canonical_values,
            facts={"days": days},
            display={
                "action": "Place temporary mail hold",
                "start_date": start_date,
                "end_date": end_date,
                "days": days,
            },
        )

    identity_token = str(meta.get("identity_token") or "")
    try:
        claims = verify_identity_token(identity_token, expected_role="customer")
    except IdentityTokenError as exc:
        return ServiceResult(
            status="refused",
            code="invalid_identity_token",
            errors=[str(exc)],
        )

    agent_key = str(load_agent_keys()["mail_hold"]["key"])
    request_id = str(meta.get("request_id") or "req_mail_hold")
    headers = {
        HEADER_AGENT_KEY: agent_key,
        HEADER_IDENTITY: identity_token,
        HEADER_IDEMPOTENCY_STEP: "mail_hold",
        HEADER_REQUEST_ID: request_id,
    }
    base: str = core_url or os.getenv("FS_CORE_URL") or DEFAULT_CORE_URL
    if core_client is not None:
        resp = await core_client.post(
            f"/customers/{claims.sub}/mail-hold",
            headers=headers,
            json=canonical_values,
        )
    else:
        async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
            resp = await client.post(
                f"/customers/{claims.sub}/mail-hold",
                headers=headers,
                json=canonical_values,
            )

    if resp.status_code != 200:
        body = (
            resp.json()
            if resp.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        return ServiceResult(
            status="refused",
            code=str(body.get("code") or "core_mail_hold_refused"),
            errors=[
                str(body.get("message") or f"Core banking refused mail hold ({resp.status_code})")
            ],
        )

    receipt = resp.json()
    return ServiceResult(
        status="completed",
        values=canonical_values,
        facts={"days": days},
        receipt=receipt,
        display={
            "start_date": start_date,
            "end_date": end_date,
            "days": days,
        },
    )
