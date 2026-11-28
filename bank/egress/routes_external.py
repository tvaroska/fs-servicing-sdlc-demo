"""USPS address standardization and external SMS phone-simulator routes (`:8030`)."""

from __future__ import annotations

import httpx
from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from bank.common.clients.egress import SmsSendResponse, UspsLookupResponse
from bank.common.ids import (
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_REQUEST_ID,
    new_vendor_call_id,
)
from bank.common.keys import load_egress_keys
from bank.egress.context import EgressCtxDep
from bank.egress.rules import EgressViolationError
from bank.egress.usps import forward_usps_address_lookup, validate_usps_query_params

router = APIRouter()


@router.get("/usps/address", response_model=UspsLookupResponse)
async def get_usps_address(
    request: Request,
    ctx: EgressCtxDep,
    egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
    req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
    conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
) -> JSONResponse:
    effective_req_id = "req_egress_unauth"
    effective_conv_id = "conv_egress_unauth"
    try:
        revoked_hashes = await ctx.get_revoked_key_hashes()
        source_agent = ctx.engine.resolve_source_agent(
            egress_key, revoked_key_hashes=revoked_hashes
        )
        effective_req_id = req_id_hdr or "req_usps"
        effective_conv_id = conv_id_hdr or "conv_usps"
        ctx.engine.check_destination_allowed(source_agent, "usps:address", route="lookup")
        clean_query, field_names = validate_usps_query_params(
            dict(request.query_params), source_agent=source_agent
        )
    except EgressViolationError as exc:
        return await ctx.violation_response(
            exc, request_id=effective_req_id, conversation_id=effective_conv_id
        )

    body, status_code, vendor_call_id = await forward_usps_address_lookup(
        clean_query, usps_client=ctx.usps_client
    )
    await ctx.record_outside_call(
        request_id=effective_req_id,
        conversation_id=effective_conv_id,
        source_agent=source_agent,
        destination="usps:address",
        vendor_call_id=vendor_call_id,
        field_names=field_names,
        status_code=status_code,
    )
    return JSONResponse(status_code=status_code, content=body)


@router.post("/sms/send", response_model=SmsSendResponse)
async def post_sms_send(
    request: Request,
    ctx: EgressCtxDep,
    egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
    req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
    conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
) -> JSONResponse:
    effective_req_id = "req_egress_unauth"
    effective_conv_id = "conv_egress_unauth"
    destination = "sms:phone_simulator"
    try:
        revoked_hashes = await ctx.get_revoked_key_hashes()
        source_agent = ctx.engine.resolve_source_agent(
            egress_key, revoked_key_hashes=revoked_hashes
        )
        effective_req_id = req_id_hdr or "req_sms"
        effective_conv_id = conv_id_hdr or "conv_sms"
        ctx.engine.check_destination_allowed(source_agent, destination, route="send")
        payload = await request.json()
        phone = str(payload.get("phone") or "").strip()
        body = str(payload.get("body") or "").strip()
        if not phone or not body:
            raise EgressViolationError(
                "invalid_sms_payload",
                "Both phone and body are required for SMS delivery",
                source_agent=source_agent,
                destination=destination,
            )
    except EgressViolationError as exc:
        return await ctx.violation_response(
            exc, request_id=effective_req_id, conversation_id=effective_conv_id
        )

    vcall_id = new_vendor_call_id()
    cred = load_egress_keys(ctx.secrets_dir).get("phone_simulator_credential", "")
    hdrs = {"Authorization": f"Bearer {cred}"}
    outbound_json = {"phone": phone, "body": body, "vendor_call_id": vcall_id}
    try:
        if ctx.phone_simulator_client is not None:
            s_resp = await ctx.phone_simulator_client.post("/sms", headers=hdrs, json=outbound_json)
        else:
            s_resp = await ctx.vendor_a2a.request_url(
                "POST", f"{ctx.phone_simulator_url}/sms", headers=hdrs, json_body=outbound_json
            )
        resp_code = s_resp.status_code
        resp_json = s_resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        return JSONResponse(
            status_code=502,
            content={"code": "phone_simulator_unavailable", "message": str(exc)},
        )

    await ctx.record_outside_call(
        request_id=effective_req_id,
        conversation_id=effective_conv_id,
        source_agent=source_agent,
        destination=destination,
        vendor_call_id=vcall_id,
        field_names=["phone", "otp_sms"],
        status_code=resp_code,
    )
    return JSONResponse(status_code=resp_code, content=resp_json)
