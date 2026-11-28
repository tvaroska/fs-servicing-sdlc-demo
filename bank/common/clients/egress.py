"""Typed HTTP client for the Egress Guard (`:8030`, `ADR-012`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from bank.common.clients.base import BaseServiceClient


class UspsLookupResponse(BaseModel):
    address: dict[str, Any] = Field(default_factory=dict)
    additionalInfo: dict[str, Any] = Field(default_factory=dict)
    valid: bool | None = None
    corrected: bool | None = None


class VendorA2AResponse(BaseModel):
    jsonrpc: str = "2.0"
    id: str | int | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class VendorReconciliationResponse(BaseModel):
    calls: list[dict[str, Any]] = Field(default_factory=list)
    cards: Any = Field(default_factory=list)


class SmsSendResponse(BaseModel):
    status: str = "delivered"
    vendor_call_id: str = ""
    message_id: str | None = None


class EgressClient(BaseServiceClient):
    """Pooled typed client for `bank.egress` (`:8030`)."""

    service_name = "egress"
    default_url = "http://localhost:8030"
    env_var = "FS_EGRESS_URL"
    default_timeout = 15.0
    key_kind = "egress"
    require_caller = True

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
        hdrs = self._service_headers(
            caller_agent or "orchestrator",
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
        hdrs = self._service_headers(
            caller_agent or "address_change",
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
        hdrs = self._service_headers(
            caller_agent or self.caller or "records",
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
        hdrs = self._service_headers(
            caller_agent or self.caller or "control_plane",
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
