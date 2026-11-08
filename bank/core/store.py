"""SQLAlchemy 2.0 Core schema and `CoreStore` over `StorageBackend` (Build Plan §3.3)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import JSON, Boolean, Column, Integer, MetaData, String, Table

from bank.common.ids import HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys, require_service_keys_present
from bank.common.store import InMemoryBackend, StorageBackend
from bank.control_plane.store import ControlPlaneStore
from bank.records.store import AuditEventCreate, EventActor, RecordsStore

CORE_METADATA = MetaData()

CUSTOMERS_TABLE = Table(
    "customers",
    CORE_METADATA,
    Column("customer_id", String(64), primary_key=True),
    Column("username", String(64), nullable=False, unique=True),
    Column("full_name", String(128), nullable=False),
    Column("email", String(128), nullable=False),
    Column("phone", String(64), nullable=False),
    Column("last_address_change_days", Integer, nullable=False, default=180),
)

ADDRESSES_TABLE = Table(
    "addresses",
    CORE_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("customer_id", String(64), nullable=False),
    Column("type", String(32), nullable=False),  # "primary" | "mailing"
    Column("street", String(256), nullable=False),
    Column("city", String(128), nullable=False),
    Column("state", String(32), nullable=False),
    Column("zip_code", String(32), nullable=False),
)

ACCOUNTS_TABLE = Table(
    "accounts",
    CORE_METADATA,
    Column("account_id", String(64), primary_key=True),
    Column("customer_id", String(64), nullable=False),
    Column("type", String(32), nullable=False),  # "checking" | "savings"
    Column("balance", String(64), nullable=False),  # Decimal stored as "5200.00"
    Column("status", String(32), nullable=False, default="open"),  # "open" | "closed"
    Column("debit_card_token", String(64), nullable=True),
)

CARDS_TABLE = Table(
    "cards",
    CORE_METADATA,
    Column("card_id", String(64), primary_key=True),
    Column("customer_id", String(64), nullable=False),
    Column("type", String(32), nullable=False),  # "debit" | "credit"
    Column("last4", String(16), nullable=False),
    Column("linked_account_id", String(64), nullable=True),
    Column("vendor", String(64), nullable=True),
    Column(
        "status", String(32), nullable=False, default="active"
    ),  # "active" | "frozen" | "cancelled"
)

MAIL_HOLDS_TABLE = Table(
    "mail_holds",
    CORE_METADATA,
    Column("hold_id", String(64), primary_key=True),
    Column("customer_id", String(64), nullable=False),
    Column("start_date", String(32), nullable=False),
    Column("end_date", String(32), nullable=False),
    Column("days", Integer, nullable=False),
    Column("created_at", String(64), nullable=False),
)

RECEIPTS_TABLE = Table(
    "receipts",
    CORE_METADATA,
    Column("receipt_id", String(64), primary_key=True),
    Column("action", String(64), nullable=False),
    Column("customer_id", String(64), nullable=False),
    Column("before", JSON, nullable=False),
    Column("after", JSON, nullable=False),
    Column("at", String(64), nullable=False),
    Column("approval_jti", String(64), nullable=True),
)

IDEMPOTENCY_STEPS_TABLE = Table(
    "idempotency_steps",
    CORE_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("jti", String(64), nullable=False),
    Column("step", String(64), nullable=False),
    Column("explicit_step", Boolean, nullable=False, default=False),
    Column("values_hash", String(64), nullable=False),
    Column("receipt", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class CoreStore:
    """Persistence and audit/revocation bridge for simulated Core Banking (`:8020`)."""

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        customers_path: Path | None = None,
        records_store: RecordsStore | None = None,
        records_url: str | None = None,
        records_client: httpx.AsyncClient | None = None,
        control_plane_store: ControlPlaneStore | None = None,
        control_plane_url: str | None = None,
        control_plane_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.backend: StorageBackend = backend or InMemoryBackend(CORE_METADATA)
        self.customers_path = customers_path
        self.records_store = records_store
        self.records_url = records_url
        self.records_client = records_client
        self.control_plane_store = control_plane_store
        self.control_plane_url = control_plane_url
        self.control_plane_client = control_plane_client
        self._seeded = False

    async def initialize(self, *, seed: bool = True) -> None:
        require_service_keys_present(
            public_keys=("web_identity", "control_plane_approval"),
            need_service_keys=True,
            need_agent_keys=True,
        )
        await self.backend.initialize()
        if seed and not self._seeded:
            from bank.core.seed import seed_core_from_yaml

            await seed_core_from_yaml(self, self.customers_path)
            self._seeded = True

    async def close(self) -> None:
        await self.backend.close()

    async def is_key_revoked(self, key_value: str) -> bool:
        """Check whether `key_value` has been revoked by the Control Plane."""
        if self.control_plane_store is not None:
            row = await self.control_plane_store.backend.select_one(
                "revoked_keys",
                where={"key_value": key_value},
            )
            return row is not None
        if self.control_plane_client is not None:
            resp = await self.control_plane_client.get("/catalog/revoked-keys")
            if resp.status_code == 200:
                return key_value in set(resp.json().get("revoked_keys") or [])
        if self.control_plane_url:
            async with httpx.AsyncClient(base_url=self.control_plane_url, timeout=5.0) as client:
                resp = await client.get("/catalog/revoked-keys")
                if resp.status_code == 200:
                    return key_value in set(resp.json().get("revoked_keys") or [])
        return False

    async def record_event(
        self,
        *,
        request_id: str,
        event_type: str,
        actor_kind: str,
        actor_id: str,
        data: Mapping[str, Any],
        conversation_id: str = "conv_system",
    ) -> None:
        """Write a `receipt` or `blocked_attempt` event to `RecordsStore` or `records_url`."""
        payload = AuditEventCreate(
            request_id=request_id,
            conversation_id=conversation_id,
            type=event_type,
            actor=EventActor(kind=actor_kind, id=actor_id),  # type: ignore[arg-type]
            data=dict(data),
        )
        if self.records_store is not None:
            await self.records_store.append_event(payload)
            return
        svc_key = load_service_keys()["core"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        body = payload.model_dump(mode="json")
        if self.records_client is not None:
            await self.records_client.post("/events", json=body, headers=headers)
        elif self.records_url:
            async with httpx.AsyncClient(base_url=self.records_url, timeout=5.0) as client:
                await client.post("/events", json=body, headers=headers)

    async def send_notice(self, notice_payload: Mapping[str, Any]) -> None:
        """Emit a customer notice to `RecordsStore`, `records_client`, or `records_url`."""
        body = dict(notice_payload)
        if self.records_store is not None:
            await self.records_store.add_notice(body)
            return
        svc_key = load_service_keys()["core"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        if self.records_client is not None:
            await self.records_client.post("/notices", json=body, headers=headers)
        elif self.records_url:
            async with httpx.AsyncClient(base_url=self.records_url, timeout=5.0) as client:
                await client.post("/notices", json=body, headers=headers)
