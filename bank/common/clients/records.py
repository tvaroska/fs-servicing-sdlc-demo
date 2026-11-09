"""Typed HTTP client for the append-only Records service (`:8010`, `ADR-012`)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from bank.common.clients.base import BaseServiceClient
from bank.common.events import (
    AgentInboundRecord,
    AgentInboundWrite,
    AgentOutboundRecord,
    AgentOutboundWrite,
    AuditEventCreate,
    AuditEventRecord,
    ModelCallRecord,
    ModelCallWrite,
    NoticeRecord,
    NoticeWrite,
    OutsideCallRecord,
    OutsideCallWrite,
)
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys


class AnchorRecordResponse(BaseModel):
    date: str
    seq: int
    hash: str
    sig: str
    at: str


class VerifyLedgerResponse(BaseModel):
    valid: bool
    checked: int
    errors: list[str] = Field(default_factory=list)
    table_errors: dict[str, list[str]] = Field(default_factory=dict)
    anchors_valid: bool = True
    anchors_checked: int = 0
    anchor_error: str | None = None


class NoticesListResponse(BaseModel):
    notices: list[NoticeRecord] = Field(default_factory=list)


class AuditExportResponse(BaseModel):
    events: list[dict[str, Any]] = Field(default_factory=list)
    model_calls: list[dict[str, Any]] = Field(default_factory=list)
    outside_calls: list[dict[str, Any]] = Field(default_factory=list)
    agent_outbound: list[dict[str, Any]] = Field(default_factory=list)
    agent_inbound: list[dict[str, Any]] = Field(default_factory=list)
    notices: list[dict[str, Any]] = Field(default_factory=list)
    retention_purges: list[dict[str, Any]] = Field(default_factory=list)
    verify: dict[str, Any] = Field(default_factory=dict)


class RequestTimelineResponse(BaseModel):
    request_id: str
    viewer_role: str
    events: list[dict[str, Any]] = Field(default_factory=list)
    model_calls: list[dict[str, Any]] = Field(default_factory=list)
    outside_calls: list[dict[str, Any]] = Field(default_factory=list)
    agent_outbound: list[dict[str, Any]] = Field(default_factory=list)
    agent_inbound: list[dict[str, Any]] = Field(default_factory=list)
    notices: list[dict[str, Any]] = Field(default_factory=list)


class PurgeRetentionResponse(BaseModel):
    purged_model_calls: int


class AuditorReportResponse(BaseModel):
    passed: bool
    compliance_rate: float
    total_events: int
    total_requests: int = 0
    chain_valid: bool
    chain_error: str | None = None
    tampered_seq: int | None = None
    anchors_valid: bool
    anchors_checked: int
    anchor_error: str | None = None
    logs_agree: bool
    log_discrepancies: list[str] = Field(default_factory=list)
    missing_approvals_count: int
    missing_approvals: list[str] = Field(default_factory=list)
    overshared_fields_count: int
    overshared_calls: list[str] = Field(default_factory=list)
    versions_stamped: bool
    unstamped_events_count: int
    blocked_bypasses: int = 0
    otp_lockouts: int = 0
    handoffs_opened: int = 0
    outside_calls_total: int = 0
    model_calls_per_request: dict[str, Any] = Field(default_factory=dict)
    recent_requests: list[dict[str, Any]] = Field(default_factory=list)


class RecordsClient(BaseServiceClient):
    """Pooled typed client for `bank.records` (`:8010`)."""

    service_name = "records"
    default_url = "http://localhost:8010"
    env_var = "FS_RECORDS_URL"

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
        client: RecordsClient | httpx.AsyncClient | None,
        *,
        base_url: str | None = None,
        caller_service: str | None = None,
        secrets_dir: Path | None = None,
    ) -> RecordsClient:
        if isinstance(client, RecordsClient):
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
        svc = caller_override or self.caller_service
        if not svc:
            msg = "RecordsClient requires caller_service to authenticate service writes"
            raise ValueError(msg)
        svc_key = load_service_keys(self.secrets_dir)[svc]
        hdrs = {HEADER_SERVICE_KEY: svc_key}
        if identity_token:
            hdrs[HEADER_IDENTITY] = identity_token
        return hdrs

    async def append_event(
        self,
        payload: AuditEventCreate,
        *,
        caller_service: str | None = None,
        identity_token: str | None = None,
    ) -> AuditEventRecord:
        return await self.request_model(
            "POST",
            "/events",
            AuditEventRecord,
            headers=self._service_headers(caller_service, identity_token=identity_token),
            json_body=payload.model_dump(mode="json", exclude_none=True),
        )

    async def log_model_call(
        self,
        payload: ModelCallWrite,
        *,
        caller_service: str | None = None,
    ) -> ModelCallRecord:
        return await self.request_model(
            "POST",
            "/model-calls",
            ModelCallRecord,
            headers=self._service_headers(caller_service or "model_gateway"),
            json_body=payload.model_dump(mode="json"),
        )

    async def log_outside_call(
        self,
        payload: OutsideCallWrite,
        *,
        caller_service: str | None = None,
    ) -> OutsideCallRecord:
        return await self.request_model(
            "POST",
            "/outside-calls",
            OutsideCallRecord,
            headers=self._service_headers(caller_service or "egress"),
            json_body=payload.model_dump(mode="json"),
        )

    async def log_agent_outbound(
        self,
        payload: AgentOutboundWrite,
        *,
        caller_service: str | None = None,
    ) -> AgentOutboundRecord:
        return await self.request_model(
            "POST",
            "/agent-outbound",
            AgentOutboundRecord,
            headers=self._service_headers(caller_service or "orchestrator"),
            json_body=payload.model_dump(mode="json"),
        )

    async def log_agent_inbound(
        self,
        payload: AgentInboundWrite,
        *,
        caller_service: str | None = None,
    ) -> AgentInboundRecord:
        svc = caller_service or self.caller_service or payload.agent
        return await self.request_model(
            "POST",
            "/agent-inbound",
            AgentInboundRecord,
            headers=self._service_headers(svc),
            json_body=payload.model_dump(mode="json"),
        )

    async def add_notice(
        self,
        payload: NoticeWrite,
        *,
        caller_service: str | None = None,
    ) -> NoticeRecord:
        return await self.request_model(
            "POST",
            "/notices",
            NoticeRecord,
            headers=self._service_headers(caller_service),
            json_body=payload.model_dump(mode="json", exclude_none=True),
        )

    async def list_notices(
        self,
        *,
        identity_token: str,
        customer_id: str | None = None,
    ) -> NoticesListResponse:
        params = {"customer": customer_id} if customer_id else None
        return await self.request_model(
            "GET",
            "/notices",
            NoticesListResponse,
            headers={HEADER_IDENTITY: identity_token},
            params=params,
        )

    async def write_anchor(
        self,
        *,
        caller_service: str | None = None,
    ) -> AnchorRecordResponse:
        return await self.request_model(
            "POST",
            "/anchor",
            AnchorRecordResponse,
            headers=self._service_headers(caller_service),
        )

    async def verify_ledger(self) -> VerifyLedgerResponse:
        return await self.request_model("GET", "/verify", VerifyLedgerResponse)

    async def export_audit(
        self,
        *,
        identity_token: str | None = None,
        caller_service: str | None = None,
    ) -> AuditExportResponse:
        hdrs = (
            {HEADER_IDENTITY: identity_token}
            if identity_token
            else self._service_headers(caller_service or "auditor")
        )
        return await self.request_model("GET", "/audit-export", AuditExportResponse, headers=hdrs)

    async def auditor_check(
        self,
        *,
        identity_token: str | None = None,
        caller_service: str | None = None,
    ) -> AuditorReportResponse:
        hdrs = (
            {HEADER_IDENTITY: identity_token}
            if identity_token
            else self._service_headers(caller_service or "auditor")
        )
        return await self.request_model(
            "GET", "/auditor-check", AuditorReportResponse, headers=hdrs
        )

    async def get_request_timeline(
        self,
        request_id: str,
        *,
        identity_token: str,
    ) -> RequestTimelineResponse:
        return await self.request_model(
            "GET",
            f"/requests/{request_id}",
            RequestTimelineResponse,
            headers={HEADER_IDENTITY: identity_token},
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
