"""Vendor catalog check, scratch body construction, and credential attachment (§3.7, Pass E1)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bank.common.ids import (
    HEADER_VENDOR_CALL_ID,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
    META_VENDOR_CALL_ID,
    new_vendor_call_id,
)
from bank.common.keys import hash_key_material, load_egress_keys, load_service_keys
from bank.egress.rules import EgressRuleEngine, EgressViolationError


def extract_a2a_servicing_request(
    rpc_body: Mapping[str, Any],
) -> tuple[str, str, dict[str, Any], str, str, str | None, str | None]:
    """Extract `(mode, skill, values, request_id, conversation_id, id_tok, appr_tok)`."""
    params = rpc_body.get("params")
    if not isinstance(params, Mapping):
        raise EgressViolationError("invalid_a2a_request", "Missing JSON-RPC params")

    raw_meta = params.get("metadata")
    metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    request_id = str(metadata.get(META_REQUEST_ID) or "req_egress")
    conversation_id = str(metadata.get(META_CONVERSATION_ID) or "conv_egress")
    id_tok = str(metadata[META_IDENTITY]).strip() if metadata.get(META_IDENTITY) else None
    appr_tok = str(metadata[META_APPROVAL]).strip() if metadata.get(META_APPROVAL) else None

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

    mode = str(data_payload.get("mode") or "prepare").strip()
    if mode not in {"prepare", "execute"}:
        raise EgressViolationError("invalid_a2a_request", f"Unsupported servicing mode: {mode!r}")

    skill = str(data_payload.get("skill") or "").strip()
    if not skill:
        raise EgressViolationError("invalid_a2a_request", "Missing skill in servicing payload")

    raw_values = data_payload.get("values")
    values = dict(raw_values) if isinstance(raw_values, Mapping) else {}
    return mode, skill, values, request_id, conversation_id, id_tok, appr_tok


def sanitize_vendor_a2a_request(
    rpc_body: Mapping[str, Any],
    *,
    source_agent: str,
    vendor_name: str,
    catalog_entry: Mapping[str, Any] | None,
    revoked_key_hashes: set[str],
    secrets_dir: Path | None = None,
) -> tuple[
    dict[str, Any],
    dict[str, str],
    str,
    list[str],
    str,
    str,
    dict[str, Any],
    str | None,
    str,
    str,
    str | None,
]:
    """Validate catalog/scope rules and build a fresh outbound JSON-RPC body from scratch.

    Because the outbound body is constructed from scratch out of `(mode, skill, filtered_values)`
    and `vendor.call_id`, internal `contextId`, `text` parts, and extra `metadata` never leak.
    """
    destination = f"vendor:{vendor_name}"
    (
        mode,
        skill,
        values,
        request_id,
        conversation_id,
        meta_identity_token,
        meta_approval_token,
    ) = extract_a2a_servicing_request(rpc_body)

    if hash_key_material(destination) in revoked_key_hashes:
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
    personal_fields = {"mailing_address", "email", "phone", "full_name"}
    for fname in field_names:
        val = values[fname]
        if isinstance(val, (dict, list)):
            raise EgressViolationError(
                "invalid_field_type",
                f"Field {fname!r} must be a scalar value, got {type(val).__name__}",
                source_agent=source_agent,
                destination=destination,
                over_shared_fields=[fname],
            )
        if mode == "prepare" and fname in personal_fields:
            raise EgressViolationError(
                "pre_consent_personal_data",
                f"Personal-data field {fname!r} cannot leave the bank during pre-consent prepare",
                source_agent=source_agent,
                destination=destination,
                over_shared_fields=[fname],
            )
    filtered_values = {fname: values[fname] for fname in field_names}

    vendor_call_id = new_vendor_call_id()
    sanitized: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": str(rpc_body.get("id") or uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [
                    {
                        "data": {
                            "mode": mode,
                            "skill": skill,
                            "values": filtered_values,
                        }
                    }
                ],
            },
            "metadata": {
                META_VENDOR_CALL_ID: vendor_call_id,
            },
        },
    }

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
        filtered_values,
        meta_identity_token,
        mode,
        skill,
        meta_approval_token,
    )
