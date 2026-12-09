"""A2A v1.0 wire envelope codec and vendor card handle resolution for the orchestrator."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from bank.common.clients import CoreClient, ServiceClientError
from bank.common.identity import (
    AGENT_OR_BANK_AUDIENCES,
    IdentityTokenError,
    verify_identity_token,
)
from bank.common.ids import META_APPROVAL, META_CONVERSATION_ID, META_IDENTITY, META_REQUEST_ID
from bank.common.servicing import ServiceResult, ServicingPayload
from bank.orchestrator.models import A2aRpcEnvelope, VendorResolution


def build_a2a_rpc_body(
    *,
    payload: ServicingPayload,
    conversation_id: str,
    identity_token: str,
    request_id: str,
    approval_token: str | None = None,
    user_text: str | None = None,
) -> A2aRpcEnvelope:
    """Build an A2A v1.0 `SendMessage` JSON-RPC envelope carrying a `ServicingPayload`."""
    parts: list[dict[str, Any]] = [{"data": payload.model_dump(mode="json")}]
    if user_text:
        parts.append({"text": user_text})
    metadata: dict[str, str] = {
        META_IDENTITY: identity_token,
        META_REQUEST_ID: request_id,
        META_CONVERSATION_ID: conversation_id,
    }
    if approval_token:
        metadata[META_APPROVAL] = approval_token
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "contextId": conversation_id,
                "parts": parts,
            },
            "metadata": metadata,
        },
    }


def extract_specialist_result(
    body: Mapping[str, Any],
    *,
    agent_name: str,
    fallback_task_id: str | None,
) -> tuple[ServiceResult, str]:
    """Decode the first structured `ServiceResult` artifact from an A2A JSON-RPC response."""
    if "error" in body and body["error"] is not None:
        rpc_err = body["error"]
        msg = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
        err = ServiceResult(
            status="refused",
            code="specialist_rpc_error",
            errors=[f"Specialist {agent_name!r} RPC error: {msg}"],
        )
        return err, fallback_task_id or "task_error"

    raw_res = body.get("result") or {}
    raw_task = raw_res.get("task") if isinstance(raw_res, Mapping) else None
    task_obj: dict[str, Any] = (
        dict(raw_task)
        if isinstance(raw_task, Mapping)
        else (dict(raw_res) if isinstance(raw_res, Mapping) else {})
    )
    resolved_task_id = str(
        task_obj.get("id") or fallback_task_id or f"task_{uuid.uuid4().hex[:8]}"
    )

    for art in task_obj.get("artifacts") or []:
        for part in art.get("parts") or []:
            if isinstance(part.get("data"), dict):
                return ServiceResult.model_validate(dict(part["data"])), resolved_task_id

    missing = ServiceResult(
        status="refused",
        code="empty_specialist_artifact",
        errors=[f"Specialist {agent_name!r} returned no ServiceResult artifact"],
    )
    return missing, resolved_task_id


def safe_customer_sub(identity_token: str) -> str:
    """Best-effort verified `sub` extraction for audit logging on error paths."""
    try:
        return verify_identity_token(
            identity_token, expected_audience=AGENT_OR_BANK_AUDIENCES
        ).sub
    except IdentityTokenError:
        return "unknown"


async def resolve_vendor_card_values(
    core_client: CoreClient,
    *,
    skill: str,
    values: Mapping[str, Any],
    customer_id: str,
    identity_token: str,
    request_id: str,
) -> VendorResolution:
    """Resolve customer card handles strictly against Core-owned opaque vendor tokens."""
    clean = dict(values)
    raw_card = str(clean.pop("card", "") or clean.get("card_token") or "").strip()
    if not raw_card:
        return VendorResolution(
            error=ServiceResult(
                status="refused",
                code="missing_card_token",
                errors=["Please specify which card on your profile to service."],
            )
        )
    try:
        handles = await core_client.get_customer_handles(
            customer_id, identity_token=identity_token, request_id=request_id
        )
    except ServiceClientError as exc:
        return VendorResolution(
            error=ServiceResult(
                status="refused",
                code=exc.code or "core_handles_failed",
                errors=["Unable to verify customer card ownership."],
            )
        )

    lower_raw = raw_card.lower()
    matched = next(
        (
            str(entry["card_id"])
            for handle, entry in handles.cards_by_handle.items()
            if entry.get("card_id")
            and lower_raw
            in {
                str(handle).lower(),
                str(entry["card_id"]).lower(),
                f"card ending {entry.get('last4', '')}".lower(),
                f"{entry.get('card_type', '')} card ending {entry.get('last4', '')}".lower(),
                str(entry.get("last4") or "").lower(),
            }
        ),
        None,
    )
    if matched is None:
        return VendorResolution(
            error=ServiceResult(
                status="refused",
                code="card_not_owned_by_customer",
                errors=["That card is not on your profile."],
            )
        )

    clean["card_token"] = matched
    if skill == "replace_card":
        # EGRESS-02 (CR-2): never trust model/user mailing_address; source from Core.
        clean.pop("mailing_address", None)
        facts = await core_client.get_customer_facts(
            customer_id, identity_token=identity_token, request_id=request_id
        )
        addrs = list(facts.addresses)
        chosen = next(
            (a for a in addrs if a.get("type") == "mailing"),
            next((a for a in addrs if a.get("type") == "primary"), None),
        )
        if chosen:
            clean["mailing_address"] = (
                f"{chosen.get('street', '')}, {chosen.get('city', '')}, "
                f"{chosen.get('state', '')} {chosen.get('zip_code', '')}"
            ).strip(", ")
    return VendorResolution(values=clean)
