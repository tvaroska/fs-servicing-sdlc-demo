"""External vendor A2A forwarding and auditor `/reconciliation` routes (`:8030`)."""

from __future__ import annotations

import httpx
from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from bank.common.clients import ServiceClientError
from bank.common.clients.egress import VendorA2AResponse, VendorReconciliationResponse
from bank.common.ids import (
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    new_vendor_call_id,
)
from bank.common.keys import load_egress_keys
from bank.egress.context import EgressCtxDep
from bank.egress.rules import EgressViolationError
from bank.egress.vendor_auth import sanitize_vendor_a2a_request

router = APIRouter()


@router.post("/vendor/{agent}/a2a", response_model=VendorA2AResponse)
async def post_vendor_a2a(
    agent: str,
    request: Request,
    ctx: EgressCtxDep,
    egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
    identity_hdr: str | None = Header(default=None, alias=HEADER_IDENTITY),
    req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
    conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
) -> JSONResponse:
    rpc_body = await request.json()
    destination = f"vendor:{agent}"
    fallback_req_id = "req_egress_unauth"
    fallback_conv_id = "conv_egress_unauth"
    try:
        revoked_hashes = await ctx.get_revoked_key_hashes()
        source_agent = ctx.engine.resolve_source_agent(
            egress_key, revoked_key_hashes=revoked_hashes
        )
        fallback_req_id = req_id_hdr or "req_egress"
        fallback_conv_id = conv_id_hdr or "conv_egress"
        ctx.engine.check_destination_allowed(source_agent, destination, route="a2a")
        catalog_entry = await ctx.get_catalog_entry(agent)
        (
            sanitized_body,
            outbound_headers,
            vendor_call_id,
            field_names,
            req_id,
            conv_id,
            filtered_values,
            meta_identity_token,
            mode,
            skill,
            meta_approval_token,
        ) = sanitize_vendor_a2a_request(
            rpc_body,
            source_agent=source_agent,
            vendor_name=agent,
            catalog_entry=catalog_entry,
            revoked_key_hashes=revoked_hashes,
            secrets_dir=ctx.secrets_dir,
        )
        effective_req_id = req_id_hdr or req_id
        effective_conv_id = conv_id_hdr or conv_id
        effective_identity = identity_hdr or meta_identity_token

        if "card_token" in filtered_values:
            await ctx.verify_customer_card_ownership(
                card_token=str(filtered_values.get("card_token") or "").strip(),
                identity_token=effective_identity,
                source_agent=source_agent,
                destination=destination,
                request_id=effective_req_id,
            )
        if mode == "execute":
            await ctx.consume_vendor_execute_token(
                vendor_name=agent,
                skill=skill,
                filtered_values=filtered_values,
                effective_identity=effective_identity,
                approval_token=meta_approval_token,
                source_agent=source_agent,
                destination=destination,
            )
    except EgressViolationError as exc:
        return await ctx.violation_response(
            exc,
            request_id=fallback_req_id,
            conversation_id=fallback_conv_id,
            include_over_shared=True,
        )

    target_url = ctx.vendor_urls.get(agent)
    if not target_url:
        return JSONResponse(
            status_code=403,
            content={"code": "unconfigured_vendor_url", "message": "Vendor URL not configured"},
        )

    try:
        env = await ctx.vendor_a2a.send_rpc(
            target_name=agent,
            target_url=target_url,
            rpc_body=sanitized_body,
            headers=outbound_headers,
        )
        resp_code = 200
        resp_json = env.model_dump(mode="json", exclude_none=True)
    except ServiceClientError as exc:
        resp_code = exc.status_code or 502
        resp_json = exc.body or {"error": {"code": exc.code, "message": exc.message}}

    await ctx.record_outside_call(
        request_id=effective_req_id,
        conversation_id=effective_conv_id,
        source_agent=source_agent,
        destination=destination,
        vendor_call_id=vendor_call_id,
        field_names=field_names,
        status_code=resp_code,
    )
    return JSONResponse(
        status_code=resp_code,
        content=resp_json,
        headers={"x-vendor-call-id": vendor_call_id},
    )


@router.get("/vendor/{agent}/reconciliation", response_model=VendorReconciliationResponse)
async def get_vendor_reconciliation(
    agent: str,
    ctx: EgressCtxDep,
    egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
    req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
    conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
) -> JSONResponse:
    effective_req_id = "req_egress_unauth"
    effective_conv_id = "conv_egress_unauth"
    destination = f"vendor:{agent}"
    try:
        revoked_hashes = await ctx.get_revoked_key_hashes()
        source_agent = ctx.engine.resolve_source_agent(
            egress_key, revoked_key_hashes=revoked_hashes
        )
        effective_req_id = req_id_hdr or "req_reconciliation"
        effective_conv_id = conv_id_hdr or "conv_reconciliation"
        ctx.engine.check_destination_allowed(source_agent, destination, route="reconciliation")
        catalog_entry = await ctx.get_catalog_entry(agent)
        if catalog_entry is None or catalog_entry.get("status") != "approved":
            raise EgressViolationError(
                "vendor_not_approved",
                f"Vendor {agent!r} is not approved in the catalog",
                source_agent=source_agent,
                destination=destination,
            )
    except EgressViolationError as exc:
        return await ctx.violation_response(
            exc, request_id=effective_req_id, conversation_id=effective_conv_id
        )

    target_url = ctx.vendor_urls.get(agent)
    named_client = ctx.vendor_clients.get(agent)
    if not target_url and named_client is None:
        return JSONResponse(
            status_code=403,
            content={"code": "unconfigured_vendor_url", "message": "Vendor URL not configured"},
        )

    vcall_id = new_vendor_call_id()
    cred = load_egress_keys(ctx.secrets_dir).get("card_vendor_credential", "")
    hdrs = {"Authorization": f"Bearer {cred}"}
    try:
        if named_client is not None:
            v_resp = await named_client.get("/reconciliation", headers=hdrs)
        else:
            v_resp = await ctx.vendor_a2a.request_url(
                "GET", f"{(target_url or '').rstrip('/')}/reconciliation", headers=hdrs
            )
        resp_code = v_resp.status_code
        resp_json = v_resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        return JSONResponse(
            status_code=502,
            content={"code": "vendor_reconciliation_failed", "message": str(exc)},
        )

    await ctx.record_outside_call(
        request_id=effective_req_id,
        conversation_id=effective_conv_id,
        source_agent=source_agent,
        destination=destination,
        vendor_call_id=vcall_id,
        field_names=[],
        status_code=resp_code,
    )
    return JSONResponse(status_code=resp_code, content=resp_json)
