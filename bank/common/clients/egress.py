"""Typed HTTP client for the Egress Guard (`:8030`, `ADR-012`)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from bank.common.clients.base import BaseServiceClient
from bank.common.ids import (
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import load_egress_keys


class UspsLookupResponse(BaseModel):
    address: dict[str, Any] = Field(default_factory=dict)


class VendorA2AResponse(BaseModel):
    jsonrpc: str = "2.0"
    id: str | int | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class EgressClient(BaseServiceClient):
    """Pooled typed client for `bank.egress` (`:8030`)."""

    service_name = "egress"
    default_url = "http://localhost:8030"
    env_var = "FS_EGRESS_URL"

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        caller_agent: str | None = None,
        secrets_dir: Path | None = None,
        timeout: float = 15.0,
    ) -> None:
        super().__init__(http_client=http_client, base_url=base_url, timeout=timeout)
        self.caller_agent = caller_agent
        self.secrets_dir = secrets_dir

    @classmethod
    def coerce(
        cls,
        client: EgressClient | httpx.AsyncClient | None,
        *,
        base_url: str | None = None,
        caller_agent: str | None = None,
        secrets_dir: Path | None = None,
    ) -> EgressClient:
        if isinstance(client, EgressClient):
            if caller_agent and not client.caller_agent:
                return cls(
                    http_client=client.http_client,
                    base_url=client.base_url,
                    caller_agent=caller_agent,
                    secrets_dir=secrets_dir or client.secrets_dir,
                )
            return client
        return cls(
            http_client=client,
            base_url=base_url,
            caller_agent=caller_agent,
            secrets_dir=secrets_dir,
        )

    def _egress_headers(
        self,
        *,
        caller_override: str | None = None,
        identity_token: str | None = None,
        request_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, str]:
        caller = caller_override or self.caller_agent
        if not caller:
            msg = "EgressClient requires caller_agent to authenticate outbound guard calls"
            raise ValueError(msg)
        key = load_egress_keys(self.secrets_dir)[caller]
        hdrs: dict[str, str] = {HEADER_EGRESS_KEY: key}
        if identity_token:
            hdrs[HEADER_IDENTITY] = identity_token
        if request_id:
            hdrs[HEADER_REQUEST_ID] = request_id
        if conversation_id:
            hdrs[HEADER_CONVERSATION_ID] = conversation_id
        return hdrs

    async def call_vendor_a2a(
        self,
        vendor_name: str,
        *,
        rpc_body: Mapping[str, Any],
        identity_token: str,
        request_id: str,
        conversation_id: str,
        caller_agent: str | None = None,
    ) -> VendorA2AResponse:
        hdrs = self._egress_headers(
            caller_override=caller_agent or "orchestrator",
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
        )
        hdrs["A2A-Version"] = "1.0"
        return await self.request_model(
            "POST",
            f"/vendor/{vendor_name}/a2a",
            VendorA2AResponse,
            headers=hdrs,
            json_body=dict(rpc_body),
        )

    async def lookup_usps_address(
        self,
        *,
        params: Mapping[str, str],
        request_id: str = "req_usps",
        conversation_id: str = "conv_usps",
        caller_agent: str | None = None,
    ) -> dict[str, Any]:
        hdrs = self._egress_headers(
            caller_override=caller_agent or "address_change",
            request_id=request_id,
            conversation_id=conversation_id,
        )
        resp = await self.request_raw(
            "GET",
            "/usps/address",
            headers=hdrs,
            params=params,
        )
        data = resp.json()
        return dict(data) if isinstance(data, dict) else {}

    async def get_vendor_reconciliation(
        self,
        vendor_name: str = "card_services",
        *,
        caller_agent: str | None = None,
    ) -> dict[str, Any]:
        hdrs = self._egress_headers(
            caller_override=caller_agent or self.caller_agent or "records",
        )
        resp = await self.request_raw(
            "GET",
            f"/vendor/{vendor_name}/reconciliation",
            headers=hdrs,
        )
        data = resp.json()
        return dict(data) if isinstance(data, dict) else {}

    async def send_otp_sms(
        self,
        *,
        phone: str,
        body: str,
        request_id: str,
        conversation_id: str = "conv_system",
        caller_agent: str | None = None,
    ) -> dict[str, Any]:
        hdrs = self._egress_headers(
            caller_override=caller_agent or self.caller_agent or "control_plane",
            request_id=request_id,
            conversation_id=conversation_id,
        )
        resp = await self.request_raw(
            "POST",
            "/sms/send",
            headers=hdrs,
            json_body={"phone": phone, "body": body},
        )
        data = resp.json()
        return dict(data) if isinstance(data, dict) else {}
