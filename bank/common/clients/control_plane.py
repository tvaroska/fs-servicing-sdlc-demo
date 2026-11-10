"""Typed HTTP client for the Control Plane (`:8000`, `ADR-012`)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from bank.common.clients.base import BaseServiceClient
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys


class CatalogEntryModel(BaseModel):
    name: str
    kind: str
    status: str
    card: dict[str, Any] = Field(default_factory=dict)
    card_sha: str
    image_digest: str
    approved_scopes: dict[str, list[str]] = Field(default_factory=dict)
    broad_personal_data: bool = False
    reviewed_by: str | None = None
    second_approved_by: str | None = None
    send_back_reason: str | None = None
    updated_at: str = ""


class CatalogListResponse(BaseModel):
    agents: list[CatalogEntryModel] = Field(default_factory=list)


class RevokedKeysResponse(BaseModel):
    revoked_key_hashes: list[str] = Field(default_factory=list)


class PolicyDecisionModel(BaseModel):
    action: str
    required_steps: list[str] = Field(default_factory=list)
    stopped: bool = False
    stop_reason: str | None = None
    stop_tag: str | None = None
    reused_otp: bool = False
    reasons: list[str] = Field(default_factory=list)
    callback_required: bool = False
    disclosure: str | None = None
    confirm_if_corrected: bool = False
    notify_old_address: bool = False
    payout: str | None = None
    policy_hash: str = ""


class ApprovalRecordModel(BaseModel):
    approval_id: str
    request_id: str
    conversation_id: str
    customer_id: str
    specialist: str
    action: str
    values: dict[str, Any] = Field(default_factory=dict)
    values_hash: str
    required_steps: list[str] = Field(default_factory=list)
    completed_steps: list[dict[str, Any]] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    disclosure: str | None = None
    callback_required: bool = False
    status: str
    otp_attempts: int = 0
    otp_expires_at: int | None = None
    token: str | None = None
    policy_hash: str
    created_at: str = ""


class OtpSendResponseModel(BaseModel):
    approval_id: str
    sent: bool
    reused: bool = False
    expires_at: int | None = None
    remaining_attempts: int = 3


class OtpVerifyResponseModel(BaseModel):
    approval_id: str
    verified: bool
    locked: bool = False
    status: str = ""
    tries_left: int = 0
    remaining_attempts: int = 0
    approval: dict[str, Any] | None = None
    approval_status: str | None = None
    handoff_id: str | None = None
    handoff: dict[str, Any] | None = None
    message: str = ""


class HandoffRecordModel(BaseModel):
    handoff_id: str
    request_id: str
    conversation_id: str
    customer_id: str
    tag: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    status: str = "open"
    created_at: str = ""


class StaffQueueResponseModel(BaseModel):
    approvals: list[dict[str, Any]] = Field(default_factory=list)
    handoffs: list[dict[str, Any]] = Field(default_factory=list)


class ControlPlaneClient(BaseServiceClient):
    """Pooled typed client for `bank.control_plane` (`:8000`)."""

    service_name = "control_plane"
    default_url = "http://localhost:8000"
    env_var = "FS_CONTROL_PLANE_URL"

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        caller_service: str | None = None,
        secrets_dir: Path | None = None,
        timeout: float = 10.0,
    ) -> None:
        super().__init__(http_client=http_client, base_url=base_url, timeout=timeout)
        self.caller_service = caller_service
        self.secrets_dir = secrets_dir

    @classmethod
    def coerce(
        cls,
        client: ControlPlaneClient | httpx.AsyncClient | None,
        *,
        base_url: str | None = None,
        caller_service: str | None = None,
        secrets_dir: Path | None = None,
    ) -> ControlPlaneClient:
        if isinstance(client, ControlPlaneClient):
            if caller_service and not client.caller_service:
                return cls(
                    http_client=client.http_client,
                    base_url=client.base_url,
                    caller_service=caller_service,
                    secrets_dir=secrets_dir or client.secrets_dir,
                )
            return client
        return cls(
            http_client=client,
            base_url=base_url,
            caller_service=caller_service,
            secrets_dir=secrets_dir,
        )

    def _service_headers(
        self,
        caller_override: str | None = None,
        *,
        identity_token: str | None = None,
    ) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        svc = caller_override or self.caller_service
        if svc:
            svc_key = load_service_keys(self.secrets_dir)[svc]
            hdrs[HEADER_SERVICE_KEY] = svc_key
        if identity_token:
            hdrs[HEADER_IDENTITY] = identity_token
        return hdrs

    async def list_catalog(
        self,
        *,
        caller_service: str | None = None,
        identity_token: str | None = None,
    ) -> list[CatalogEntryModel]:
        res = await self.request_model(
            "GET",
            "/catalog",
            CatalogListResponse,
            headers=self._service_headers(caller_service, identity_token=identity_token),
        )
        return res.agents

    async def list_approved_catalog(
        self,
        *,
        caller_service: str | None = None,
        identity_token: str | None = None,
    ) -> list[CatalogEntryModel]:
        res = await self.request_model(
            "GET",
            "/catalog/approved",
            CatalogListResponse,
            headers=self._service_headers(caller_service, identity_token=identity_token),
        )
        return res.agents

    async def register_internal_card(
        self,
        *,
        card: Mapping[str, Any],
        image_digest: str,
        request_id: str = "req_deploy",
        caller_service: str | None = None,
    ) -> CatalogEntryModel:
        return await self.request_model(
            "POST",
            "/catalog/register",
            CatalogEntryModel,
            headers=self._service_headers(caller_service or "registrar"),
            json_body={
                "card": dict(card),
                "image_digest": image_digest,
                "request_id": request_id,
            },
        )

    async def upload_vendor_card(
        self,
        *,
        card: Mapping[str, Any],
        request_id: str = "req_catalog",
        identity_token: str | None = None,
        caller_service: str | None = None,
    ) -> CatalogEntryModel:
        return await self.request_model(
            "POST",
            "/catalog/vendor-cards",
            CatalogEntryModel,
            headers=self._service_headers(caller_service, identity_token=identity_token),
            json_body={
                "card": dict(card),
                "request_id": request_id,
            },
        )

    async def get_revoked_key_hashes(
        self,
        *,
        caller_service: str | None = None,
    ) -> set[str]:
        res = await self.request_model(
            "GET",
            "/catalog/revoked-keys",
            RevokedKeysResponse,
            headers=self._service_headers(caller_service),
        )
        return set(res.revoked_key_hashes)

    async def decide_policy(
        self,
        *,
        action: str,
        facts: Mapping[str, Any] | None = None,
        values: Mapping[str, Any] | None = None,
        customer_id: str | None = None,
        conversation_id: str | None = None,
        identity_token: str | None = None,
        request_id: str = "req_policy",
        caller_service: str | None = None,
    ) -> PolicyDecisionModel:
        return await self.request_model(
            "POST",
            "/policy/decide",
            PolicyDecisionModel,
            headers=self._service_headers(caller_service, identity_token=identity_token),
            json_body={
                "action": action,
                "facts": dict(facts or {}),
                "values": dict(values or {}),
                "customer_id": customer_id,
                "conversation_id": conversation_id,
                "request_id": request_id,
            },
        )

    async def create_approval(
        self,
        *,
        request_id: str,
        conversation_id: str,
        customer_id: str,
        specialist: str,
        action: str,
        values: Mapping[str, Any],
        facts: Mapping[str, Any] | None = None,
        identity_token: str | None = None,
        caller_service: str | None = None,
    ) -> ApprovalRecordModel:
        return await self.request_model(
            "POST",
            "/approvals",
            ApprovalRecordModel,
            headers=self._service_headers(caller_service, identity_token=identity_token),
            json_body={
                "request_id": request_id,
                "conversation_id": conversation_id,
                "customer_id": customer_id,
                "specialist": specialist,
                "action": action,
                "values": dict(values),
                "facts": dict(facts or {}),
            },
        )

    async def get_approval(
        self,
        approval_id: str,
        *,
        caller_service: str | None = None,
        identity_token: str | None = None,
    ) -> ApprovalRecordModel:
        return await self.request_model(
            "GET",
            f"/approvals/{approval_id}",
            ApprovalRecordModel,
            headers=self._service_headers(caller_service, identity_token=identity_token),
        )

    async def record_consent(
        self,
        approval_id: str,
        *,
        identity_token: str,
        decision: str = "approve",
    ) -> ApprovalRecordModel:
        return await self.request_model(
            "POST",
            f"/approvals/{approval_id}/consent",
            ApprovalRecordModel,
            headers={HEADER_IDENTITY: identity_token},
            json_body={"decision": decision},
        )

    async def send_otp(
        self,
        approval_id: str,
        *,
        caller_service: str | None = None,
        identity_token: str | None = None,
    ) -> OtpSendResponseModel:
        return await self.request_model(
            "POST",
            f"/approvals/{approval_id}/otp/send",
            OtpSendResponseModel,
            headers=self._service_headers(caller_service, identity_token=identity_token),
            json_body={},
        )

    async def verify_otp(
        self,
        approval_id: str,
        *,
        code: str,
        identity_token: str,
    ) -> OtpVerifyResponseModel:
        return await self.request_model(
            "POST",
            f"/approvals/{approval_id}/otp/verify",
            OtpVerifyResponseModel,
            headers={HEADER_IDENTITY: identity_token},
            json_body={"code": code},
        )

    async def create_handoff(
        self,
        *,
        request_id: str,
        conversation_id: str,
        customer_id: str,
        tag: str,
        summary: str,
        details: Mapping[str, Any] | None = None,
        caller_service: str | None = None,
    ) -> HandoffRecordModel:
        return await self.request_model(
            "POST",
            "/handoffs",
            HandoffRecordModel,
            headers=self._service_headers(caller_service),
            json_body={
                "request_id": request_id,
                "conversation_id": conversation_id,
                "customer_id": customer_id,
                "tag": tag,
                "summary": summary,
                "details": dict(details or {}),
            },
        )

    async def proxy_request(
        self,
        method: str,
        subpath: str,
        *,
        identity_token: str,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
    ) -> httpx.Response:
        hdrs = {HEADER_IDENTITY: identity_token}
        if content and content_type:
            hdrs["content-type"] = content_type
        return await self.request_raw(
            method,
            f"/{subpath.lstrip('/')}",
            headers=hdrs,
            params=params,
            content=content,
            allow_non_2xx=True,
        )

    async def apply_baseline(
        self,
        *,
        signed_bundle: Mapping[str, Any],
        request_id: str = "req_deploy",
        caller_service: str | None = None,
    ) -> list[CatalogEntryModel]:
        res = await self.request_model(
            "POST",
            "/catalog/baseline",
            CatalogListResponse,
            headers=self._service_headers(caller_service or "registrar"),
            json_body={
                "manifest": dict(signed_bundle.get("manifest") or {}),
                "signature": str(signed_bundle.get("signature") or ""),
                "request_id": request_id,
            },
        )
        return res.agents
