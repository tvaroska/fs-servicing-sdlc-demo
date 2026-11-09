"""SQLAlchemy 2.0 Core schema and `ControlPlaneStore` over `StorageBackend` (Build Plan §3.2)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import JSON, Boolean, Column, Integer, MetaData, String, Table, Text

from bank.common.ids import HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys, require_service_keys_present
from bank.common.store import InMemoryBackend, StorageBackend
from bank.control_plane.policy import PolicyEngine
from bank.records.store import AuditEventCreate, EventActor, RecordsStore

CONTROL_PLANE_METADATA = MetaData()

CATALOG_TABLE = Table(
    "catalog",
    CONTROL_PLANE_METADATA,
    Column("name", String(64), primary_key=True),
    Column("kind", String(32), nullable=False),  # "internal" | "vendor"
    Column(
        "status", String(32), nullable=False
    ),  # "pending" | "reviewed" | "approved" | "suspended"
    Column("card", JSON, nullable=False),
    Column("card_sha", String(64), nullable=False),
    Column("image_digest", String(128), nullable=False),
    Column("approved_scopes", JSON, nullable=False),
    Column("broad_personal_data", Boolean, nullable=False, default=False),
    Column("reviewed_by", String(64), nullable=True),
    Column("second_approved_by", String(64), nullable=True),
    Column("send_back_reason", Text, nullable=True),
    Column("updated_at", String(64), nullable=False),
)

REVOKED_KEYS_TABLE = Table(
    "revoked_keys",
    CONTROL_PLANE_METADATA,
    Column("key_value", String(128), primary_key=True),
    Column("agent_name", String(64), nullable=False),
    Column("revoked_at", String(64), nullable=False),
)

APPROVALS_TABLE = Table(
    "approvals",
    CONTROL_PLANE_METADATA,
    Column("approval_id", String(64), primary_key=True),
    Column("request_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("customer_id", String(64), nullable=False),
    Column("specialist", String(64), nullable=False),
    Column("action", String(64), nullable=False),
    Column("values", JSON, nullable=False),
    Column("values_hash", String(64), nullable=False),
    Column("required_steps", JSON, nullable=False),
    Column("completed_steps", JSON, nullable=False),
    Column("reasons", JSON, nullable=False),
    Column("disclosure", String(64), nullable=True),
    Column("callback_required", Boolean, nullable=False, default=False),
    Column("status", String(32), nullable=False),  # "pending" | "approved" | "rejected" | "locked"
    Column("otp_code", String(16), nullable=True),
    Column("otp_attempts", Integer, nullable=False, default=0),
    Column("otp_expires_at", Integer, nullable=True),
    Column("token", Text, nullable=True),
    Column("policy_hash", String(64), nullable=False),
    Column("created_at", String(64), nullable=False),
)

PLAN_OTP_WINDOWS_TABLE = Table(
    "plan_otp_windows",
    CONTROL_PLANE_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("customer_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("verified_at_epoch", Integer, nullable=False),
    Column("expires_at_epoch", Integer, nullable=False),
    Column("step_record", JSON, nullable=False),
)

CALLBACKS_TABLE = Table(
    "staff_callbacks",
    CONTROL_PLANE_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("approval_id", String(64), nullable=False),
    Column("staff_id", String(64), nullable=False),
    Column("outcome", String(32), nullable=False),
    Column("notes", Text, nullable=True),
    Column("logged_at_epoch", Integer, nullable=False),
    Column("logged_at", String(64), nullable=False),
)

HANDOFFS_TABLE = Table(
    "handoffs",
    CONTROL_PLANE_METADATA,
    Column("handoff_id", String(64), primary_key=True),
    Column("request_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("customer_id", String(64), nullable=False),
    Column("tag", String(64), nullable=False),
    Column("summary", Text, nullable=False),
    Column("details", JSON, nullable=False),
    Column("status", String(32), nullable=False, default="open"),
    Column("created_at", String(64), nullable=False),
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class ControlPlaneStore:
    """Shared state and audit/notice sink for the Control Plane (`:8000`)."""

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        policy_path: Path | None = None,
        vendors_path: Path | None = None,
        customers_path: Path | None = None,
        records_store: RecordsStore | None = None,
        records_url: str | None = None,
        records_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.backend: StorageBackend = backend or InMemoryBackend(CONTROL_PLANE_METADATA)
        self.policy = PolicyEngine(policy_path)
        self.vendors_path = vendors_path
        self.customers_path = customers_path
        self.records_store = records_store
        self.records_url = records_url
        self.records_client = records_client
        if self.records_store is not None:
            self.records_store.set_version_provider(self.get_catalog_version_stamps)

    async def get_catalog_version_stamps(self) -> dict[str, Any]:
        """Return current policy hash and catalog `card_sha` / `image_digest` maps."""
        rows = await self.backend.select_rows("catalog", order_by="name")
        agent_cards: dict[str, str] = {}
        image_digests: dict[str, str] = {}
        for row in rows:
            if row.get("status") == "approved":
                name = str(row["name"])
                agent_cards[name] = str(row["card_sha"])
                image_digests[name] = str(row["image_digest"])
        return {
            "policy_hash": self.policy.policy_hash,
            "agent_cards": agent_cards,
            "image_digests": image_digests,
        }

    async def initialize(self) -> None:
        require_service_keys_present(
            private_keys=("control_plane_approval",),
            public_keys=("web_identity", "control_plane_approval"),
            need_service_keys=True,
        )
        await self.backend.initialize()

    async def close(self) -> None:
        await self.backend.close()

    async def record_event(
        self,
        *,
        request_id: str,
        event_type: str,
        actor_kind: str,
        actor_id: str,
        data: Mapping[str, Any],
        conversation_id: str = "conv_system",
        versions: Mapping[str, Any] | None = None,
    ) -> None:
        """Emit an audit event to `RecordsStore` (in-process) or `records_url` (HTTP)."""
        merged_versions: dict[str, Any] = await self.get_catalog_version_stamps()
        if versions:
            merged_versions.update(versions)
        payload = AuditEventCreate(
            request_id=request_id,
            conversation_id=conversation_id,
            type=event_type,
            actor=EventActor(kind=actor_kind, id=actor_id),  # type: ignore[arg-type]
            data=dict(data),
            versions=merged_versions,
        )
        if self.records_store is not None:
            await self.records_store.append_event(payload)
            return
        svc_key = load_service_keys()["control_plane"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        body = payload.model_dump(mode="json")
        if self.records_client is not None:
            await self.records_client.post("/events", json=body, headers=headers)
        elif self.records_url:
            async with httpx.AsyncClient(base_url=self.records_url, timeout=5.0) as client:
                await client.post("/events", json=body, headers=headers)

    async def send_notice(
        self,
        *,
        request_id: str,
        customer_id: str,
        channel: str,
        destination: str,
        subject: str,
        body: str,
    ) -> None:
        """Emit a customer notice to `RecordsStore` or `records_url`."""
        notice_payload = {
            "request_id": request_id,
            "customer_id": customer_id,
            "channel": channel,
            "destination": destination,
            "subject": subject,
            "body": body,
        }
        if self.records_store is not None:
            await self.records_store.add_notice(notice_payload)
            return
        svc_key = load_service_keys()["control_plane"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        if self.records_client is not None:
            await self.records_client.post("/notices", json=notice_payload, headers=headers)
        elif self.records_url:
            async with httpx.AsyncClient(base_url=self.records_url, timeout=5.0) as client:
                await client.post("/notices", json=notice_payload, headers=headers)
