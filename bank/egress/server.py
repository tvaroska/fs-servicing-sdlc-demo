"""FastAPI server for the Egress Guard (`:8030`, Build Plan §3.7)."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from bank.common.ids import (
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_REQUEST_ID,
    HEADER_SERVICE_KEY,
)
from bank.common.keys import load_service_keys, require_service_keys_present
from bank.control_plane.store import ControlPlaneStore
from bank.egress.rules import EgressRuleEngine, EgressViolationError
from bank.egress.usps import forward_usps_address_lookup, validate_usps_query_params
from bank.egress.vendor_auth import sanitize_vendor_a2a_request
from bank.records.store import AuditEventCreate, EventActor, RecordsStore

REVOKED_CACHE_TTL_SECONDS = 2.0


def create_egress_app(
    *,
    control_plane_store: ControlPlaneStore | None = None,
    control_plane_url: str | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    records_store: RecordsStore | None = None,
    records_url: str | None = None,
    records_client: httpx.AsyncClient | None = None,
    vendor_clients: dict[str, httpx.AsyncClient] | None = None,
    vendor_urls: dict[str, str] | None = None,
    usps_client: httpx.AsyncClient | None = None,
    config_path: Path | None = None,
    secrets_dir: Path | None = None,
) -> FastAPI:
    """Create the Egress Guard FastAPI application (`:8030`)."""
    engine = EgressRuleEngine(config_path=config_path, secrets_dir=secrets_dir)
    cp_url: str = (
        control_plane_url or os.getenv("FS_CONTROL_PLANE_URL") or "http://localhost:8000"
    )
    rec_url: str = records_url or os.getenv("FS_RECORDS_URL") or "http://localhost:8010"
    v_clients = dict(vendor_clients or {})
    v_urls = dict(
        vendor_urls
        or {
            "card_services": os.getenv("FS_CARD_VENDOR_URL", "http://localhost:8401"),
        }
    )

    revoked_cache: dict[str, Any] = {"expires_at": 0.0, "keys": set()}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        require_service_keys_present(
            secrets_dir=secrets_dir,
            need_service_keys=True,
            need_egress_keys=True,
        )
        yield

    app = FastAPI(
        title="Springfield Savings — Egress Guard",
        version="1.0.0",
        lifespan=lifespan,
    )

    async def _get_revoked_keys() -> set[str]:
        now = time.monotonic()
        if now < float(revoked_cache["expires_at"]):
            return set(revoked_cache["keys"])
        if control_plane_store is not None:
            rows = await control_plane_store.backend.select_rows("revoked_keys")
            keys = {str(r["key_value"]) for r in rows}
        elif control_plane_client is not None:
            resp = await control_plane_client.get("/catalog/revoked-keys")
            keys = set(resp.json().get("revoked_keys") or []) if resp.status_code == 200 else set()
        else:
            async with httpx.AsyncClient(base_url=cp_url, timeout=5.0) as client:
                resp = await client.get("/catalog/revoked-keys")
                keys = (
                    set(resp.json().get("revoked_keys") or [])
                    if resp.status_code == 200
                    else set()
                )
        revoked_cache["keys"] = keys
        revoked_cache["expires_at"] = now + REVOKED_CACHE_TTL_SECONDS
        return keys

    async def _get_catalog_entry(agent_name: str) -> dict[str, Any] | None:
        if control_plane_store is not None:
            return await control_plane_store.backend.select_one(
                "catalog", where={"name": agent_name}
            )
        if control_plane_client is not None:
            resp = await control_plane_client.get("/catalog")
            if resp.status_code == 200:
                for row in resp.json().get("agents") or []:
                    if row.get("name") == agent_name:
                        return dict(row)
            return None
        async with httpx.AsyncClient(base_url=cp_url, timeout=5.0) as client:
            resp = await client.get("/catalog")
            if resp.status_code == 200:
                for row in resp.json().get("agents") or []:
                    if row.get("name") == agent_name:
                        return dict(row)
        return None

    async def _record_blocked_attempt(
        *,
        request_id: str,
        conversation_id: str,
        exc: EgressViolationError,
    ) -> None:
        payload = AuditEventCreate(
            request_id=request_id,
            conversation_id=conversation_id,
            type="blocked_attempt",
            actor=EventActor(kind="service", id="egress"),
            data={
                "code": exc.code,
                "message": exc.message,
                "source_agent": exc.source_agent,
                "destination": exc.destination,
                "over_shared_fields": exc.over_shared_fields,
            },
        )
        if records_store is not None:
            await records_store.append_event(payload)
            return
        svc_key = load_service_keys(secrets_dir)["egress"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        body = payload.model_dump(mode="json")
        if records_client is not None:
            await records_client.post("/events", json=body, headers=headers)
        else:
            async with httpx.AsyncClient(base_url=rec_url, timeout=5.0) as client:
                await client.post("/events", json=body, headers=headers)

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
        payload = {
            "request_id": request_id,
            "conversation_id": conversation_id,
            "source_agent": source_agent,
            "destination": destination,
            "vendor_call_id": vendor_call_id,
            "field_names": field_names,
            "status_code": status_code,
        }
        if records_store is not None:
            await records_store.log_outside_call(payload)
            return
        svc_key = load_service_keys(secrets_dir)["egress"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        if records_client is not None:
            await records_client.post("/outside-calls", json=payload, headers=headers)
        else:
            async with httpx.AsyncClient(base_url=rec_url, timeout=5.0) as client:
                await client.post("/outside-calls", json=payload, headers=headers)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "egress"}

    @app.post("/vendor/{agent}/a2a")
    async def post_vendor_a2a(
        agent: str,
        request: Request,
        egress_key: str | None = Header(default=None, alias=HEADER_EGRESS_KEY),
        req_id_hdr: str | None = Header(default=None, alias=HEADER_REQUEST_ID),
        conv_id_hdr: str | None = Header(default=None, alias=HEADER_CONVERSATION_ID),
    ) -> JSONResponse:
        rpc_body = await request.json()
        destination = f"vendor:{agent}"
        fallback_req_id = req_id_hdr or "req_egress"
        fallback_conv_id = conv_id_hdr or "conv_egress"
        try:
            revoked = await _get_revoked_keys()
            source_agent = engine.resolve_source_agent(egress_key, revoked_keys=revoked)
            engine.check_destination_allowed(source_agent, destination)
            catalog_entry = await _get_catalog_entry(agent)
            (
                sanitized_body,
                outbound_headers,
                vendor_call_id,
                field_names,
                req_id,
                conv_id,
            ) = sanitize_vendor_a2a_request(
                rpc_body,
                source_agent=source_agent,
                vendor_name=agent,
                catalog_entry=catalog_entry,
                revoked_keys=revoked,
                secrets_dir=secrets_dir,
            )
            effective_req_id = req_id_hdr or req_id
            effective_conv_id = conv_id_hdr or conv_id
        except EgressViolationError as exc:
            await _record_blocked_attempt(
                request_id=fallback_req_id,
                conversation_id=fallback_conv_id,
                exc=exc,
            )
            return JSONResponse(
                status_code=403,
                content={
                    "code": exc.code,
                    "message": exc.message,
                    "detail": exc.message,
                    "over_shared_fields": exc.over_shared_fields,
                },
            )

        target_client = v_clients.get(agent)
        target_url = v_urls.get(agent) or str(
            (catalog_entry or {}).get("card", {}).get("url") or "http://localhost:8401"
        )
        if target_client is not None:
            resp = await target_client.post(
                "/",
                json=sanitized_body,
                headers=outbound_headers,
            )
        else:
            async with httpx.AsyncClient(base_url=target_url, timeout=15.0) as client:
                resp = await client.post(
                    "/",
                    json=sanitized_body,
                    headers=outbound_headers,
                )

        await _record_outside_call(
            request_id=effective_req_id,
            conversation_id=effective_conv_id,
            source_agent=source_agent,
            destination=destination,
            vendor_call_id=vendor_call_id,
            field_names=field_names,
            status_code=resp.status_code,
        )
        return JSONResponse(
            status_code=resp.status_code,
            content=resp.json(),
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
            revoked = await _get_revoked_keys()
            source_agent = engine.resolve_source_agent(egress_key, revoked_keys=revoked)
            engine.check_destination_allowed(source_agent, "usps:address")
            clean_query, field_names = validate_usps_query_params(
                dict(request.query_params),
                source_agent=source_agent,
            )
        except EgressViolationError as exc:
            await _record_blocked_attempt(
                request_id=effective_req_id,
                conversation_id=effective_conv_id,
                exc=exc,
            )
            return JSONResponse(
                status_code=403,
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

    return app


app = create_egress_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8030"))
    uvicorn.run(create_egress_app(), host="0.0.0.0", port=port)
