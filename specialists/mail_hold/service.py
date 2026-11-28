"""Plain Python business logic for the Mail Hold specialist (`:8202`, Build Plan §5.2, Pass E1)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx

from bank.common.clients import CoreClient, ServiceClientError
from bank.common.identity import (
    AGENT_OR_BANK_AUDIENCES,
    IdentityTokenError,
    verify_identity_token,
)
from bank.common.servicing import ServiceResult, ServicingPayload


def _resolve_dates(
    values: dict[str, Any],
    *,
    today: date | None = None,
) -> tuple[str, str, int] | ServiceResult:
    resolved_today = today or date.today()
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

    days = int((end_dt - start_dt).days)
    if days < 1:
        return ServiceResult(
            status="refused",
            code="invalid_hold_duration",
            errors=["Mail hold end_date must be at least 1 day after start_date"],
        )
    if start_dt < resolved_today:
        return ServiceResult(
            status="refused",
            code="past_start_date",
            errors=[
                f"Mail hold start_date ({start_dt.isoformat()}) cannot be in the past "
                f"(today is {resolved_today.isoformat()})"
            ],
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
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    today: date | None = None,
) -> ServiceResult:
    """Handle `prepare` and `execute` for `mail_hold` via shared `CoreClient`."""
    if payload.mode != "prepare" and core_client is None:
        msg = "handle_mail_hold requires a shared CoreClient created in app lifespan"
        raise TypeError(msg)
    resolved = _resolve_dates(payload.values, today=today)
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
        claims = verify_identity_token(
            identity_token,
            expected_role="customer",
            expected_audience=AGENT_OR_BANK_AUDIENCES,
        )
    except IdentityTokenError as exc:
        return ServiceResult(
            status="refused",
            code="invalid_identity_token",
            errors=[str(exc)],
        )

    if core_client is None:
        msg = "handle_mail_hold requires a shared CoreClient created in app lifespan"
        raise TypeError(msg)
    core_typed = CoreClient.coerce(core_client, base_url=core_url, caller_agent="mail_hold")
    request_id = str(meta.get("request_id") or "req_mail_hold")
    try:
        receipt_model = await core_typed.create_mail_hold(
            claims.sub,
            start_date=start_date,
            end_date=end_date,
            identity_token=identity_token,
            request_id=request_id,
            agent_name="mail_hold",
        )
    except ServiceClientError as exc:
        return ServiceResult(
            status="refused",
            code=exc.code or "core_mail_hold_refused",
            errors=[exc.message],
        )

    return ServiceResult(
        status="completed",
        values=canonical_values,
        facts={"days": days},
        receipt=receipt_model.model_dump(mode="json"),
        display={
            "start_date": start_date,
            "end_date": end_date,
            "days": days,
        },
    )
