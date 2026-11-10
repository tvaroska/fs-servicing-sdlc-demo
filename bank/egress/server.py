"""FastAPI server for the Egress Guard (`:8030`, Build Plan §3.7, Pass E1)."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.clients import (
    A2AClient,
    ControlPlaneClient,
    CoreClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.events import AuditEventCreate, OutsideCallWrite
from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.ids import (
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    new_vendor_call_id,
)
from bank.common.keys import (
    load_egress_keys,
    load_public_key_pem,
    require_service_keys_present,
)
from bank.control_plane.policy import PolicyEngine
from bank.egress.rules import EgressRuleEngine, EgressViolationError
from bank.egress.usps import forward_usps_address_lookup, validate_usps_query_params
from bank.egress.vendor_auth import sanitize_vendor_a2a_request

REVOKED_CACHE_TTL_SECONDS = 2.0


def create_egress_app(
    *,
    control_plane_url: str | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    vendor_clients: Mapping[str, httpx.AsyncClient] | None = None,
    vendor_urls: Mapping[str, str] | None = None,
    usps_client: httpx.AsyncClient | None = None,
    phone_simulator_client: httpx.AsyncClient | None = None,
    phone_simulator_url: str | None = None,
    config_path: Path | None = None,
    secrets_dir: Path | None = None,
) -> FastAPI:
    """Create the Egress Guard FastAPI application (`:8030`)."""
    engine = EgressRuleEngine(config_path=config_path, secrets_dir=secrets_dir)
    policy_engine = PolicyEngine()
    cp_typed = ControlPlaneClient.coerce(
        control_plane_client,
        base_url=control_plane_url,
        caller_service="egress",
        secrets_dir=secrets_dir,
    )
    rec_typed = RecordsClient.coerce(
        records_client,
        base_url=records_url,
        caller_service="egress",
        secrets_dir=secrets_dir,
    )
    has_core = bool(
        core_client is not None or core_url or os.getenv("FS_CORE_URL")
    )
    core_typed: CoreClient | None = (
        CoreClient.coerce(
            core_client,
            base_url=core_url,
            caller_agent="egress",
            secrets_dir=secrets_dir,
        )
        if has_core
        else None
    )
    vendor_a2a = A2AClient(named_clients=vendor_clients, timeout=15.0)
    v_urls = dict(
        vendor_urls
        or {
            "card_services": os.getenv("FS_CARD_VENDOR_URL", "http://localhost:8401"),
        }
    )
    eff_phone_url = (
        phone_simulator_url
        or os.getenv("FS_PHONE_SIMULATOR_URL")
        or "http://localhost:8402"
    ).rstrip("/")

    revoked_cache: dict[str, Any] = {"expires_at": 0.0, "hashes": set()}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        require_service_keys_present(
            secrets_dir=secrets_dir,
            need_service_keys=True,
            need_egress_keys=True,
        )
        yield
        await vendor_a2a.aclose()
        await cp_typed.aclose()
        await rec_typed.aclose()
        if core_typed is not None:
            await core_typed.aclose()

    app = FastAPI(
        title="Springfield Savings — Egress Guard",
        version="1.0.0",
        lifespan=lifespan,
    )

    async def _get_revoked_key_hashes() -> set[str]:
        now = time.monotonic()
        if now < float(revoked_cache["expires_at"]):
            return set(revoked_cache["hashes"])
        try:
            hashes = await cp_typed.get_revoked_key_hashes(caller_service="egress")
        except ServiceClientError as exc:
            raise EgressViolationError(
                "revocation_check_failed",
                f"Unable to verify key revocation status: {exc}",
                status_code=503,
            ) from exc
        revoked_cache["hashes"] = hashes
        revoked_cache["expires_at"] = now + REVOKED_CACHE_TTL_SECONDS
        return hashes

    async def _get_catalog_entry(agent_name: str) -> dict[str, Any] | None:
        try:
            entries = await cp_typed.list_catalog(caller_service="egress")
        except ServiceClientError as exc:
            raise EgressViolationError(
                "catalog_check_failed",
                f"Unable to verify catalog status for {agent_name!r}: {exc}",
                status_code=503,
            ) from exc
        for entry in entries:
            if entry.name == agent_name:
                return entry.model_dump(mode="json")
        return None

    async def _verify_customer_card_ownership(
        *,
        card_token: str,
        identity_token: str | None,
        source_agent: str,
        destination: str,
        request_id: str,
    ) -> None:
        if not identity_token or not identity_token.strip():
            raise EgressViolationError(
                "missing_customer_identity",
                "Customer identity token required to verify card ownership at egress",
                source_agent=source_agent,
                destination=destination,
            )
        try:
            claims = verify_identity_token(identity_token, expected_role="customer")
        except IdentityTokenError as exc:
            raise EgressViolationError(
                "invalid_customer_identity",
                f"Invalid customer identity token on vendor call: {exc}",
                source_agent=source_agent,
                destination=destination,
            ) from exc

        if core_typed is None:
            raise EgressViolationError(
                "card_ownership_check_failed",
                "Core client not configured on egress; refusing card_token call fail-closed",
                source_agent=source_agent,
                destination=destination,
            )
        try:
            handles = await core_typed.get_customer_handles(
                claims.sub,
                identity_token=identity_token,
                request_id=request_id,
                agent_name="egress",
            )
        except ServiceClientError as exc:
            raise EgressViolationError(
                "card_ownership_check_failed",
                f"Unable to verify card ownership against Core: {exc}",
                source_agent=source_agent,
                destination=destination,
            ) from exc

        owned_tokens = {
            str(card_info.get("card_id") or "")
            for card_info in handles.cards_by_handle.values()
            if card_info.get("card_id")
        }
        if not card_token or card_token not in owned_tokens:
            raise EgressViolationError(
                "unowned_card_token",
                f"Card token is not one of authenticated customer {claims.sub!r}'s own cards",
                source_agent=source_agent,
                destination=destination,
            )

    async def _record_blocked_attempt(
        *,
        request_id: str,
        conversation_id: str,
        exc: EgressViolationError,
    ) -> None:
        await rec_typed.append_event(
            AuditEventCreate(
                request_id=request_id,
                conversation_id=conversation_id,
                type="blocked_attempt",
                data={
                    "code": exc.code,
                    "message": exc.message,
                    "source_agent": exc.source_agent,
                    "destination": exc.destination,
                    "over_shared_fields": exc.over_shared_fields,
                },
            ),
            caller_service="egress",
        )

    async def _record_outside_call(
        *,
        request_id: str,
        conversation_id: str,
        source_agent: str,
        destination: str,
        vendor_call_id: str,
        field_names: list[str],
        status_code: int,
    ) -> None:
        await rec_typed.log_outside_call(
            OutsideCallWrite(
                request_id=request_id,
                conversation_id=conversation_id,
                source_agent=source_agent,
                destination=destination,
                vendor_call_id=vendor_call_id,
                field_names=field_names,
                status_code=status_code,
            ),
            caller_service="egress",
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "egress"}

    @app.post("/vendor/{agent}/a2a")
    async def post_vendor_a2a(
        agent: str,
        request: Request,
        egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
        identity_hdr: str | None = Header(default=None, alias=HEADER_IDENTITY),
        req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
        conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
    ) -> JSONResponse:
        rpc_body = await request.json()
        destination = f"vendor:{agent}"
        fallback_req_id = req_id_hdr or "req_egress"
        fallback_conv_id = conv_id_hdr or "conv_egress"
        try:
            revoked_hashes = await _get_revoked_key_hashes()
            source_agent = engine.resolve_source_agent(
                egress_key, revoked_key_hashes=revoked_hashes
            )
            engine.check_destination_allowed(source_agent, destination, route="a2a")
            catalog_entry = await _get_catalog_entry(agent)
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
                secrets_dir=secrets_dir,
            )
            effective_req_id = req_id_hdr or req_id
            effective_conv_id = conv_id_hdr or conv_id
            effective_identity = identity_hdr or meta_identity_token

            if mode == "execute":
                policy_spec = policy_engine.actions.get(skill)
                if policy_spec is None:
                    raise EgressViolationError(
                        "missing_policy_entry",
                        f"Vendor skill {skill!r} has no policy entry in policy.yaml",
                        source_agent=source_agent,
                        destination=destination,
                    )
                if policy_spec.get("steps"):
                    if not effective_identity or not effective_identity.strip():
                        raise EgressViolationError(
                            "missing_customer_identity",
                            f"Customer identity token required to execute {skill!r}",
                            source_agent=source_agent,
                            destination=destination,
                        )
                    try:
                        exec_id_claims = verify_identity_token(
                            effective_identity, expected_role="customer"
                        )
                    except IdentityTokenError as exc:
                        raise EgressViolationError(
                            "invalid_customer_identity",
                            f"Invalid customer identity token on {skill!r}: {exc}",
                            source_agent=source_agent,
                            destination=destination,
                        ) from exc
                    if not meta_approval_token:
                        raise EgressViolationError(
                            "missing_approval_token",
                            f"Signed approval token required to execute vendor skill {skill!r}",
                            source_agent=source_agent,
                            destination=destination,
                        )
                    try:
                        verify_approval_token(
                            meta_approval_token,
                            expected_aud=agent,
                            expected_sub=exec_id_claims.sub,
                            expected_act=skill,
                            expected_values=filtered_values,
                            public_key_pem=load_public_key_pem(
                                "control_plane_approval", secrets_dir
                            ),
                        )
                    except ApprovalTokenError as exc:
                        raise EgressViolationError(
                            "invalid_approval_token",
                            f"Invalid approval token for vendor skill {skill!r}: {exc}",
                            source_agent=source_agent,
                            destination=destination,
                        ) from exc

            if "card_token" in filtered_values:
                raw_card_tok = str(filtered_values.get("card_token") or "").strip()
                await _verify_customer_card_ownership(
                    card_token=raw_card_tok,
                    identity_token=effective_identity,
                    source_agent=source_agent,
                    destination=destination,
                    request_id=effective_req_id,
                )
        except EgressViolationError as exc:
            try:
                await _record_blocked_attempt(
                    request_id=fallback_req_id,
                    conversation_id=fallback_conv_id,
                    exc=exc,
                )
            except ServiceClientError as rec_exc:
                return JSONResponse(
                    status_code=503,
                    content={
                        "code": "audit_ledger_unavailable",
                        "message": f"Audit ledger unreachable; failing closed: {rec_exc}",
                        "detail": f"Audit ledger unreachable; failing closed: {rec_exc}",
                    },
                )
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "code": exc.code,
                    "message": exc.message,
                    "detail": exc.message,
                    "over_shared_fields": exc.over_shared_fields,
                },
            )

        # Vendor URL comes exclusively from trusted config (`v_urls`), never untrusted card URL
        target_url = v_urls.get(agent)
        if not target_url:
            return JSONResponse(
                status_code=403,
                content={"code": "unconfigured_vendor_url", "message": "Vendor URL not configured"},
            )

        try:
            env = await vendor_a2a.send_rpc(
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

        await _record_outside_call(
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

    @app.get("/usps/address")
    async def get_usps_address(
        request: Request,
        egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
        req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
        conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
    ) -> JSONResponse:
        effective_req_id = req_id_hdr or "req_usps"
        effective_conv_id = conv_id_hdr or "conv_usps"
        try:
            revoked_hashes = await _get_revoked_key_hashes()
            source_agent = engine.resolve_source_agent(
                egress_key, revoked_key_hashes=revoked_hashes
            )
            engine.check_destination_allowed(
                source_agent, "usps:address", route="lookup"
            )
            clean_query, field_names = validate_usps_query_params(
                dict(request.query_params),
                source_agent=source_agent,
            )
        except EgressViolationError as exc:
            try:
                await _record_blocked_attempt(
                    request_id=effective_req_id,
                    conversation_id=effective_conv_id,
                    exc=exc,
                )
            except ServiceClientError as rec_exc:
                return JSONResponse(
                    status_code=503,
                    content={
                        "code": "audit_ledger_unavailable",
                        "message": f"Audit ledger unreachable; failing closed: {rec_exc}",
                        "detail": f"Audit ledger unreachable; failing closed: {rec_exc}",
                    },
                )
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "code": exc.code,
                    "message": exc.message,
                    "detail": exc.message,
                },
            )

        body, status_code, vendor_call_id = await forward_usps_address_lookup(
            clean_query,
            usps_client=usps_client,
        )
        await _record_outside_call(
            request_id=effective_req_id,
            conversation_id=effective_conv_id,
            source_agent=source_agent,
            destination="usps:address",
            vendor_call_id=vendor_call_id,
            field_names=field_names,
            status_code=status_code,
        )
        return JSONResponse(status_code=status_code, content=body)

    @app.get("/vendor/{agent}/reconciliation")
    async def get_vendor_reconciliation(
        agent: str,
        egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
        req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
        conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
    ) -> JSONResponse:
        effective_req_id = req_id_hdr or "req_reconciliation"
        effective_conv_id = conv_id_hdr or "conv_reconciliation"
        destination = f"vendor:{agent}"
        try:
            revoked_hashes = await _get_revoked_key_hashes()
            source_agent = engine.resolve_source_agent(
                egress_key, revoked_key_hashes=revoked_hashes
            )
            engine.check_destination_allowed(
                source_agent, destination, route="reconciliation"
            )
            catalog_entry = await _get_catalog_entry(agent)
            if catalog_entry is None or catalog_entry.get("status") != "approved":
                raise EgressViolationError(
                    "vendor_not_approved",
                    f"Vendor {agent!r} is not approved in the catalog",
                    source_agent=source_agent,
                    destination=destination,
                )
        except ServiceClientError as cp_exc:
            return JSONResponse(
                status_code=503,
                content={
                    "code": "catalog_unavailable",
                    "message": f"Catalog lookup failed closed: {cp_exc}",
                    "detail": f"Catalog lookup failed closed: {cp_exc}",
                },
            )
        except EgressViolationError as exc:
            try:
                await _record_blocked_attempt(
                    request_id=effective_req_id,
                    conversation_id=effective_conv_id,
                    exc=exc,
                )
            except ServiceClientError as rec_exc:
                return JSONResponse(
                    status_code=503,
                    content={
                        "code": "audit_ledger_unavailable",
                        "message": f"Audit ledger unreachable; failing closed: {rec_exc}",
                        "detail": f"Audit ledger unreachable; failing closed: {rec_exc}",
                    },
                )
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "code": exc.code,
                    "message": exc.message,
                    "detail": exc.message,
                },
            )

        target_url = v_urls.get(agent)
        if not target_url and not (vendor_clients and agent in vendor_clients):
            return JSONResponse(
                status_code=403,
                content={"code": "unconfigured_vendor_url", "message": "Vendor URL not configured"},
            )

        vcall_id = new_vendor_call_id()
        cred = load_egress_keys(secrets_dir).get("card_vendor_credential", "")
        hdrs = {"Authorization": f"Bearer {cred}"}
        named_client = vendor_clients.get(agent) if vendor_clients else None
        try:
            if named_client is not None:
                v_resp = await named_client.get("/reconciliation", headers=hdrs)
            else:
                v_resp = await vendor_a2a._pool.get(
                    f"{(target_url or '').rstrip('/')}/reconciliation",
                    headers=hdrs,
                )
            resp_code = v_resp.status_code
            resp_json = v_resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return JSONResponse(
                status_code=502,
                content={"code": "vendor_reconciliation_failed", "message": str(exc)},
            )
        await _record_outside_call(
            request_id=effective_req_id,
            conversation_id=effective_conv_id,
            source_agent=source_agent,
            destination=destination,
            vendor_call_id=vcall_id,
            field_names=[],
            status_code=resp_code,
        )
        return JSONResponse(status_code=resp_code, content=resp_json)

    @app.post("/sms/send")
    async def post_sms_send(
        request: Request,
        egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
        req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
        conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
    ) -> JSONResponse:
        effective_req_id = req_id_hdr or "req_sms"
        effective_conv_id = conv_id_hdr or "conv_sms"
        destination = "sms:phone_simulator"
        try:
            revoked_hashes = await _get_revoked_key_hashes()
            source_agent = engine.resolve_source_agent(
                egress_key, revoked_key_hashes=revoked_hashes
            )
            engine.check_destination_allowed(source_agent, destination, route="send")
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
            try:
                await _record_blocked_attempt(
                    request_id=effective_req_id,
                    conversation_id=effective_conv_id,
                    exc=exc,
                )
            except ServiceClientError as rec_exc:
                return JSONResponse(
                    status_code=503,
                    content={
                        "code": "audit_ledger_unavailable",
                        "message": f"Audit ledger unreachable; failing closed: {rec_exc}",
                        "detail": f"Audit ledger unreachable; failing closed: {rec_exc}",
                    },
                )
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "code": exc.code,
                    "message": exc.message,
                    "detail": exc.message,
                },
            )

        vcall_id = new_vendor_call_id()
        cred = load_egress_keys(secrets_dir).get("phone_simulator_credential", "")
        hdrs = {"Authorization": f"Bearer {cred}"}
        outbound_json = {"phone": phone, "body": body, "vendor_call_id": vcall_id}
        try:
            if phone_simulator_client is not None:
                s_resp = await phone_simulator_client.post("/sms", headers=hdrs, json=outbound_json)
            else:
                s_resp = await vendor_a2a._pool.post(
                    f"{eff_phone_url}/sms",
                    headers=hdrs,
                    json=outbound_json,
                )
            resp_code = s_resp.status_code
            resp_json = s_resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return JSONResponse(
                status_code=502,
                content={"code": "phone_simulator_unavailable", "message": str(exc)},
            )

        await _record_outside_call(
            request_id=effective_req_id,
            conversation_id=effective_conv_id,
            source_agent=source_agent,
            destination=destination,
            vendor_call_id=vcall_id,
            field_names=["phone", "otp_sms"],
            status_code=resp_code,
        )
        return JSONResponse(status_code=resp_code, content=resp_json)

    return app


def __getattr__(name: str) -> Any:
    if name == "app":
        return create_egress_app()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8030"))
    uvicorn.run(create_egress_app(), host="0.0.0.0", port=port)
