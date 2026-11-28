"""SQLAlchemy 2.0 Core schema and `ControlPlaneStore` over `StorageBackend` (Pass E1)."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel
from sqlalchemy import JSON, Boolean, Column, Integer, MetaData, String, Table, Text

from bank.common.clients import (
    CoreClient,
    EgressClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.events import AuditEventCreate, AuditEventType, NoticeWrite, serialize_event_data
from bank.common.keys import REPO_ROOT, require_service_keys_present
from bank.common.store import InMemoryBackend, StorageBackend
from bank.control_plane.policy import PolicyEngine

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
    Column("baseline_locked", Boolean, nullable=False, default=False),
    Column("reviewed_by", String(64), nullable=True),
    Column("second_approved_by", String(64), nullable=True),
    Column("send_back_reason", Text, nullable=True),
    Column("updated_at", String(64), nullable=False),
)

REVOKED_KEYS_TABLE = Table(
    "revoked_keys",
    CONTROL_PLANE_METADATA,
    Column("key_hash", String(64), primary_key=True),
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
    Column("planned_actions", JSON, nullable=False, default=list),
    Column("required_steps", JSON, nullable=False),
    Column("completed_steps", JSON, nullable=False),
    Column("reasons", JSON, nullable=False),
    Column("disclosure", String(64), nullable=True),
    Column("callback_required", Boolean, nullable=False, default=False),
    Column("status", String(32), nullable=False),  # "pending" | "approved" | "rejected" | "locked"
    Column("otp_hmac", String(128), nullable=True),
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
    Column("request_id", String(64), nullable=False, default=""),
    Column("allowed_actions", JSON, nullable=False, default=list),
    Column("verified_at_epoch", Integer, nullable=False),
    Column("expires_at_epoch", Integer, nullable=False),
    Column("step_record", JSON, nullable=False),
)

CUSTOMER_OTP_LOCKOUTS_TABLE = Table(
    "customer_otp_lockouts",
    CONTROL_PLANE_METADATA,
    Column("customer_id", String(64), primary_key=True),
    Column("failed_attempts", Integer, nullable=False, default=0),
    Column("locked", Boolean, nullable=False, default=False),
    Column("locked_at", String(64), nullable=True),
    Column("updated_at", String(64), nullable=False),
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
    """Shared state and HTTP client bridge for the Control Plane (`:8000`)."""

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        policy_path: Path | None = None,
        vendors_path: Path | None = None,
        customers_path: Path | None = None,
        records_url: str | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        core_url: str | None = None,
        core_client: CoreClient | httpx.AsyncClient | None = None,
        egress_url: str | None = None,
        egress_client: EgressClient | httpx.AsyncClient | None = None,
        otp_generator: Callable[[], str] | None = None,
    ) -> None:
        self.backend: StorageBackend = backend or InMemoryBackend(CONTROL_PLANE_METADATA)
        self.policy = PolicyEngine(policy_path)
        self.vendors_path = vendors_path
        self.customers_path = customers_path
        self.otp_generator = otp_generator

        has_records = bool(records_client is not None or records_url)
        self._records_client: RecordsClient | None = (
            RecordsClient.coerce(
                records_client,
                base_url=records_url,
                caller_service="control_plane",
            )
            if has_records
            else None
        )

        has_core = bool(core_client is not None or core_url)
        self._core_client: CoreClient | None = (
            CoreClient.coerce(
                core_client,
                base_url=core_url,
                caller_agent="control_plane",
            )
            if has_core
            else None
        )

        has_egress = bool(egress_client is not None or egress_url)
        self._egress_client: EgressClient | None = (
            EgressClient.coerce(
                egress_client,
                base_url=egress_url,
                caller_agent="control_plane",
            )
            if has_egress
            else None
        )

    @property
    def records_client(self) -> RecordsClient | None:
        return self._records_client

    @records_client.setter
    def records_client(self, value: RecordsClient | httpx.AsyncClient | None) -> None:
        self._records_client = (
            RecordsClient.coerce(value, caller_service="control_plane")
            if value is not None
            else None
        )

    @property
    def core_client(self) -> CoreClient | None:
        return self._core_client

    @core_client.setter
    def core_client(self, value: CoreClient | httpx.AsyncClient | None) -> None:
        self._core_client = (
            CoreClient.coerce(value, caller_agent="control_plane") if value is not None else None
        )

    @property
    def egress_client(self) -> EgressClient | None:
        return self._egress_client

    @egress_client.setter
    def egress_client(self, value: EgressClient | httpx.AsyncClient | None) -> None:
        self._egress_client = (
            EgressClient.coerce(value, caller_agent="control_plane") if value is not None else None
        )

    def generate_otp(self, digits: int = 6) -> str:
        if self.otp_generator is not None:
            return self.otp_generator()
        upper = 10**digits
        return f"{secrets.randbelow(upper):0{digits}d}"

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

    def _require_records_client(self) -> RecordsClient:
        client = self._records_client
        if client is None:
            msg = "ControlPlaneStore requires a records_client (fail-closed audit requirement)"
            raise RuntimeError(msg)
        return client

    async def initialize(self) -> None:
        require_service_keys_present(
            private_keys=("control_plane_approval",),
            public_keys=("web_identity", "control_plane_approval", "deployer"),
            need_service_keys=True,
            need_otp_hmac_key=True,
        )
        self._require_records_client()
        await self.backend.initialize()

    async def close(self) -> None:
        rec_client = self._records_client
        if rec_client is not None:
            await rec_client.aclose()
        if self._core_client is not None:
            await self._core_client.aclose()
        if self._egress_client is not None:
            await self._egress_client.aclose()
        await self.backend.close()

    async def resolve_policy_facts(
        self,
        *,
        action: str,
        customer_id: str | None,
        values: Mapping[str, Any] | None = None,
        caller_facts: Mapping[str, Any] | None = None,
        identity_token: str | None = None,
        request_id: str = "req_policy",
    ) -> dict[str, Any]:
        """Populate authoritative policy facts (`balance`, `address_changed_days`) from Core."""
        merged: dict[str, Any] = dict(caller_facts or {})
        vals = dict(values or {})

        # Never trust caller-supplied `balance`, `address_changed_days`, or `sanctions_hit`.
        merged.pop("balance", None)
        merged.pop("address_changed_days", None)
        merged.pop("sanctions_hit", None)

        if vals.get("reason") is not None:
            merged["reason"] = vals["reason"]
        if vals.get("initial_deposit") is not None:
            merged["deposit"] = vals["initial_deposit"]
            merged["initial_deposit"] = vals["initial_deposit"]

        needs_core = action in {"close_account", "open_account"}
        core_facts = None
        if needs_core and customer_id and self._core_client is not None:
            try:
                core_facts = await self._core_client.get_customer_facts(
                    customer_id,
                    identity_token=identity_token,
                    request_id=request_id,
                    agent_name="control_plane",
                )
            except ServiceClientError:
                pass

        if action == "close_account" and core_facts is not None:
            merged["address_changed_days"] = core_facts.address_changed_days
            target_acct = str(vals.get("account_id") or merged.get("account_id") or "")
            if target_acct and target_acct in core_facts.balances:
                merged["balance"] = core_facts.balances[target_acct]
            elif len(core_facts.balances) == 1 and not target_acct:
                merged["balance"] = next(iter(core_facts.balances.values()))

        if action == "open_account" and core_facts is not None:
            full_name = str(core_facts.full_name or "").strip()
            sanc_file = REPO_ROOT / "config" / "sanctions.yaml"
            if full_name and sanc_file.is_file():
                raw_sanc = yaml.safe_load(sanc_file.read_text(encoding="utf-8")) or {}
                names = {
                    str(n).strip().lower()
                    for n in (raw_sanc.get("sanctioned_names") or [])
                    if str(n).strip()
                }
                merged["sanctions_hit"] = full_name.lower() in names

        return merged

    async def revoke_key_hash(
        self,
        *,
        key_hash: str,
        agent_name: str,
        reason: str = "revoked",
    ) -> None:
        """Record a revoked agent or service key SHA-256 hash."""
        del reason
        existing = await self.backend.select_one("revoked_keys", where={"key_hash": key_hash})
        if existing is None:
            await self.backend.insert_row(
                "revoked_keys",
                {
                    "key_hash": key_hash,
                    "agent_name": agent_name,
                    "revoked_at": utc_now_iso(),
                },
            )

    async def is_key_hash_revoked(self, key_hash: str) -> bool:
        """Check whether an agent or service key SHA-256 hash has been revoked."""
        row = await self.backend.select_one("revoked_keys", where={"key_hash": key_hash})
        return row is not None

    async def deliver_otp_sms(
        self,
        *,
        request_id: str,
        conversation_id: str,
        phone: str,
        body: str,
    ) -> dict[str, Any]:
        """Deliver a one-time verification code via Egress Guard to the external phone simulator."""
        if self._egress_client is None:
            msg = "ControlPlaneStore requires an egress_client to deliver SMS OTP codes"
            raise RuntimeError(msg)
        return await self._egress_client.send_otp_sms(
            phone=phone,
            body=body,
            request_id=request_id,
            conversation_id=conversation_id,
            caller_agent="control_plane",
        )

    async def record_event(
        self,
        *,
        request_id: str,
        event_type: AuditEventType,
        actor_kind: str = "service",
        actor_id: str = "control_plane",
        data: BaseModel | Mapping[str, Any],
        conversation_id: str = "conv_system",
        versions: Mapping[str, Any] | None = None,
        identity_token: str | None = None,
    ) -> None:
        """Emit an audit event to `RecordsClient`."""
        del actor_kind, actor_id
        merged_versions: dict[str, Any] = await self.get_catalog_version_stamps()
        if versions:
            merged_versions.update(versions)
        payload = AuditEventCreate(
            request_id=request_id,
            conversation_id=conversation_id,
            type=event_type,
            data=serialize_event_data(data),
            versions=merged_versions,
        )
        await self._require_records_client().append_event(
            payload,
            caller_service="control_plane",
            identity_token=identity_token,
        )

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
        """Emit a customer notice to `RecordsClient`."""
        await self._require_records_client().add_notice(
            NoticeWrite(
                request_id=request_id,
                customer_id=customer_id,
                channel=channel,
                destination=destination,
                subject=subject,
                body=body,
            ),
            caller_service="control_plane",
        )
