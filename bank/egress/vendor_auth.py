"""Vendor catalog check, internal-ID stripping, and bank credential attachment (Build Plan §3.7)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bank.common.ids import (
    HEADER_VENDOR_CALL_ID,
    META_CONVERSATION_ID,
    META_REQUEST_ID,
    META_VENDOR_CALL_ID,
    new_vendor_call_id,
)
from bank.common.keys import load_egress_keys, load_service_keys
from bank.egress.rules import EgressRuleEngine, EgressViolationError


def extract_a2a_servicing_request(
    rpc_body: Mapping[str, Any],
) -> tuple[str, dict[str, Any], str, str]:
    """Extract `(skill, values, request_id, conversation_id)` from an A2A `SendMessage` body."""
    params = rpc_body.get("params")
    if not isinstance(params, Mapping):
        raise EgressViolationError("invalid_a2a_request", "Missing JSON-RPC params")

    raw_meta = params.get("metadata")
    metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    request_id = str(metadata.get(META_REQUEST_ID) or "req_egress")
    conversation_id = str(metadata.get(META_CONVERSATION_ID) or "conv_egress")

    message = params.get("message")
    parts = message.get("parts") if isinstance(message, Mapping) else None
    if not isinstance(parts, list) or not parts:
        raise EgressViolationError("invalid_a2a_request", "Missing A2A message parts")

    data_payload: Mapping[str, Any] | None = None
    for part in parts:
        if isinstance(part, Mapping) and isinstance(part.get("data"), Mapping):
            data_payload = part["data"]
            break

    if data_payload is None:
        raise EgressViolationError("invalid_a2a_request", "Missing servicing data part")

    skill = str(data_payload.get("skill") or "").strip()
    if not skill:
        raise EgressViolationError("invalid_a2a_request", "Missing skill in servicing payload")

    raw_values = data_payload.get("values")
    values = dict(raw_values) if isinstance(raw_values, Mapping) else {}
    return skill, values, request_id, conversation_id


def sanitize_vendor_a2a_request(
    rpc_body: Mapping[str, Any],
    *,
    source_agent: str,
    vendor_name: str,
    catalog_entry: Mapping[str, Any] | None,
    revoked_keys: set[str],
    secrets_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[str, str], str, list[str], str, str]:
    """Validate catalog/scope rules, strip `fs.*` metadata, and attach `vendor.call_id` + auth.

    Returns `(sanitized_rpc_body, outbound_headers, vendor_call_id, field_names, req_id, conv_id)`.
    """
    destination = f"vendor:{vendor_name}"
    skill, values, request_id, conversation_id = extract_a2a_servicing_request(rpc_body)

    if destination in revoked_keys:
        raise EgressViolationError(
            "vendor_suspended",
            f"Vendor agent {vendor_name!r} is suspended (key revoked)",
            source_agent=source_agent,
            destination=destination,
        )

    if catalog_entry is None:
        raise EgressViolationError(
            "vendor_not_registered",
            f"Vendor agent {vendor_name!r} is not registered in the catalog",
            source_agent=source_agent,
            destination=destination,
        )

    status = str(catalog_entry.get("status") or "")
    if status == "suspended":
        raise EgressViolationError(
            "vendor_suspended",
            f"Vendor agent {vendor_name!r} is suspended in the catalog",
            source_agent=source_agent,
            destination=destination,
        )
    if status != "approved":
        raise EgressViolationError(
            "vendor_not_approved",
            f"Vendor agent {vendor_name!r} has status {status!r} (must be 'approved')",
            source_agent=source_agent,
            destination=destination,
        )

    approved_scopes = catalog_entry.get("approved_scopes")
    if not isinstance(approved_scopes, Mapping):
        approved_scopes = {}

    field_names = EgressRuleEngine.check_skill_data_scope(
        source_agent=source_agent,
        destination=destination,
        skill=skill,
        values=values,
        approved_scopes=approved_scopes,
    )

    vendor_call_id = new_vendor_call_id()
    sanitized: dict[str, Any] = copy.deepcopy(dict(rpc_body))
    params = dict(sanitized.get("params") or {})
    raw_meta = params.get("metadata")
    clean_meta: dict[str, Any] = {}
    if isinstance(raw_meta, Mapping):
        for k, v in raw_meta.items():
            key_str = str(k)
            if not key_str.startswith("fs."):
                clean_meta[key_str] = v
    clean_meta[META_VENDOR_CALL_ID] = vendor_call_id
    params["metadata"] = clean_meta
    sanitized["params"] = params

    egress_keys = load_egress_keys(secrets_dir)
    if "card_vendor_credential" in egress_keys:
        vendor_cred = egress_keys["card_vendor_credential"]
    else:
        svc_keys = load_service_keys(secrets_dir)
        vendor_cred = svc_keys["card_vendor_credential"]
    outbound_headers = {
        "Authorization": f"Bearer {vendor_cred}",
        HEADER_VENDOR_CALL_ID: vendor_call_id,
        "A2A-Version": "1.0",
    }
    return (
        sanitized,
        outbound_headers,
        vendor_call_id,
        field_names,
        request_id,
        conversation_id,
    )
