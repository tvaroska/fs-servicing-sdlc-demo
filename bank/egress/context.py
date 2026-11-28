"""Shared runtime state, revocation cache, ownership checks, and audit helpers for Egress."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Column, MetaData, PrimaryKeyConstraint, String, Table

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.clients import (
    A2AClient,
    ControlPlaneClient,
    CoreClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.events import AuditEventCreate, BlockedAttemptEventData, OutsideCallWrite
from bank.common.identity import (
    AGENT_OR_BANK_AUDIENCES,
    IdentityTokenError,
    verify_identity_token,
)
from bank.common.keys import load_public_key_pem
from bank.common.policy import load_policy_config
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.egress.rules import EgressRuleEngine, EgressViolationError

REVOKED_CACHE_TTL_SECONDS = 2.0

EGRESS_METADATA = MetaData()

VENDOR_USED_TOKENS_TABLE = Table(
    "vendor_used_tokens",
    EGRESS_METADATA,
    Column("jti", String(64), nullable=False),
    Column("skill", String(64), nullable=False),
    Column("values_hash", String(64), nullable=False),
    Column("used_at", String(64), nullable=False),
    PrimaryKeyConstraint("jti", "skill"),
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class EgressContext:
    """Holds clients, policy/rule engines, and cached revocation hashes for `bank.egress`."""

    def __init__(
        self,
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
        backend: StorageBackend | None = None,
    ) -> None:
        self.secrets_dir = secrets_dir
        db_url = os.getenv("FS_EGRESS_DB_URL")
        if backend is not None:
            self.backend: StorageBackend = backend
        elif db_url:
            self.backend = SqlBackend(EGRESS_METADATA, db_url)
        else:
            self.backend = InMemoryBackend(EGRESS_METADATA)
        self._backend_initialized = False
        self._init_lock = asyncio.Lock()
        self.engine = EgressRuleEngine(config_path=config_path, secrets_dir=secrets_dir)
        self.policy_config = load_policy_config()
        self.cp_typed = ControlPlaneClient.coerce(
            control_plane_client,
            base_url=control_plane_url,
            caller_service="egress",
            secrets_dir=secrets_dir,
        )
        self.rec_typed = RecordsClient.coerce(
            records_client,
            base_url=records_url,
            caller_service="egress",
            secrets_dir=secrets_dir,
        )
        has_core = bool(core_client is not None or core_url or os.getenv("FS_CORE_URL"))
        self.core_typed: CoreClient | None = (
            CoreClient.coerce(
                core_client, base_url=core_url, caller_agent="egress", secrets_dir=secrets_dir
            )
            if has_core
            else None
        )
        self.vendor_clients = dict(vendor_clients or {})
        self.vendor_a2a = A2AClient(named_clients=vendor_clients, timeout=15.0)
        self.vendor_urls = dict(
            vendor_urls
            or {"card_services": os.getenv("FS_CARD_VENDOR_URL", "http://localhost:8401")}
        )
        self.usps_client = usps_client
        self.phone_simulator_client = phone_simulator_client
        self.phone_simulator_url = (
            phone_simulator_url or os.getenv("FS_PHONE_SIMULATOR_URL") or "http://localhost:8402"
        ).rstrip("/")
        self._revoked_expires_at = 0.0
        self._revoked_hashes: set[str] = set()

    async def initialize(self) -> None:
        async with self._init_lock:
            if not self._backend_initialized:
                await self.backend.initialize()
                self._backend_initialized = True

    async def aclose(self) -> None:
        await self.vendor_a2a.aclose()
        await self.cp_typed.aclose()
        await self.rec_typed.aclose()
        if self.core_typed is not None:
            await self.core_typed.aclose()
        await self.backend.close()

    async def get_revoked_key_hashes(self) -> set[str]:
        now = time.monotonic()
        if now < self._revoked_expires_at:
            return set(self._revoked_hashes)
        try:
            hashes = await self.cp_typed.get_revoked_key_hashes(caller_service="egress")
        except ServiceClientError as exc:
            raise EgressViolationError(
                "revocation_check_failed",
                f"Unable to verify key revocation status: {exc}",
                status_code=503,
            ) from exc
        self._revoked_hashes = hashes
        self._revoked_expires_at = now + REVOKED_CACHE_TTL_SECONDS
        return hashes

    async def get_catalog_entry(self, agent_name: str) -> dict[str, Any] | None:
        try:
            entries = await self.cp_typed.list_catalog(caller_service="egress")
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

    async def consume_vendor_execute_token(
        self,
        *,
        vendor_name: str,
        skill: str,
        filtered_values: Mapping[str, Any],
        effective_identity: str | None,
        approval_token: str | None,
        source_agent: str,
        destination: str,
    ) -> None:
        policy_spec = self.policy_config.actions.get(skill)
        if policy_spec is None:
            raise EgressViolationError(
                "missing_policy_entry",
                f"Vendor skill {skill!r} has no policy entry in policy.yaml",
                source_agent=source_agent,
                destination=destination,
            )
        if not policy_spec.get("steps"):
            return
        if not effective_identity or not effective_identity.strip():
            raise EgressViolationError(
                "missing_customer_identity",
                f"Customer identity token required to execute {skill!r}",
                source_agent=source_agent,
                destination=destination,
            )
        try:
            exec_claims = verify_identity_token(
                effective_identity,
                expected_role="customer",
                expected_audience=AGENT_OR_BANK_AUDIENCES,
            )
        except IdentityTokenError as exc:
            raise EgressViolationError(
                "invalid_customer_identity",
                f"Invalid customer identity token on {skill!r}: {exc}",
                source_agent=source_agent,
                destination=destination,
            ) from exc
        if not approval_token:
            raise EgressViolationError(
                "missing_approval_token",
                f"Signed approval token required to execute vendor skill {skill!r}",
                source_agent=source_agent,
                destination=destination,
            )
        try:
            appr_claims = verify_approval_token(
                approval_token,
                expected_aud=vendor_name,
                expected_sub=exec_claims.sub,
                expected_act=skill,
                expected_values=filtered_values,
                expected_step=skill,
                public_key_pem=load_public_key_pem("control_plane_approval", self.secrets_dir),
            )
        except ApprovalTokenError as exc:
            raise EgressViolationError(
                "invalid_approval_token",
                f"Invalid approval token for vendor skill {skill!r}: {exc}",
                source_agent=source_agent,
                destination=destination,
            ) from exc

        await self.initialize()
        async with self.backend.transaction() as tx:
            existing = await tx.select_one(
                "vendor_used_tokens",
                where={"jti": appr_claims.jti, "skill": skill},
            )
            if existing is not None:
                raise EgressViolationError(
                    "replayed_approval_token",
                    f"Approval token {appr_claims.jti!r} has already been consumed for {skill!r}",
                    status_code=409,
                    source_agent=source_agent,
                    destination=destination,
                )
            await tx.insert_row(
                "vendor_used_tokens",
                {
                    "jti": appr_claims.jti,
                    "skill": skill,
                    "values_hash": appr_claims.vals,
                    "used_at": _utc_now_iso(),
                },
            )

    async def verify_customer_card_ownership(
        self,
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
            claims = verify_identity_token(
                identity_token,
                expected_role="customer",
                expected_audience=AGENT_OR_BANK_AUDIENCES,
            )
        except IdentityTokenError as exc:
            raise EgressViolationError(
                "invalid_customer_identity",
                f"Invalid customer identity token on vendor call: {exc}",
                source_agent=source_agent,
                destination=destination,
            ) from exc
        if self.core_typed is None:
            raise EgressViolationError(
                "card_ownership_check_failed",
                "Core client not configured on egress; refusing card_token call fail-closed",
                source_agent=source_agent,
                destination=destination,
            )
        try:
            handles = await self.core_typed.get_customer_handles(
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
            str(info.get("card_id") or "")
            for info in handles.cards_by_handle.values()
            if info.get("card_id")
        }
        if not card_token or card_token not in owned_tokens:
            raise EgressViolationError(
                "unowned_card_token",
                f"Card token is not one of authenticated customer {claims.sub!r}'s own cards",
                source_agent=source_agent,
                destination=destination,
            )

    async def violation_response(
        self,
        exc: EgressViolationError,
        *,
        request_id: str,
        conversation_id: str,
        include_over_shared: bool = False,
    ) -> JSONResponse:
        try:
            await self.rec_typed.append_event(
                AuditEventCreate(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    type="blocked_attempt",
                    data=BlockedAttemptEventData(
                        code=exc.code,
                        message=exc.message,
                        source_agent=exc.source_agent,
                        destination=exc.destination,
                        over_shared_fields=exc.over_shared_fields,
                    ).model_dump(mode="json", exclude_none=True),
                ),
                caller_service="egress",
            )
        except ServiceClientError as rec_exc:
            msg = f"Audit ledger unreachable; failing closed: {rec_exc}"
            return JSONResponse(
                status_code=503,
                content={"code": "audit_ledger_unavailable", "message": msg, "detail": msg},
            )
        body: dict[str, Any] = {
            "code": exc.code,
            "message": exc.message,
            "detail": exc.message,
        }
        if include_over_shared:
            body["over_shared_fields"] = exc.over_shared_fields
        return JSONResponse(status_code=exc.status_code, content=body)

    async def record_outside_call(
        self,
        *,
        request_id: str,
        conversation_id: str,
        source_agent: str,
        destination: str,
        vendor_call_id: str,
        field_names: list[str],
        status_code: int,
    ) -> None:
        await self.rec_typed.log_outside_call(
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


def get_egress_ctx(request: Request) -> EgressContext:
    ctx: EgressContext = request.app.state.ctx
    return ctx


EgressCtxDep = Annotated[EgressContext, Depends(get_egress_ctx)]
