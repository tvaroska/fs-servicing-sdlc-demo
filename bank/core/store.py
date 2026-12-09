"""SQLAlchemy 2.0 Core schema and `CoreStore` over `StorageBackend` (Build Plan §3.3, Pass E1)."""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)

from bank.common.clients import (
    ControlPlaneClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.events import AuditEventCreate, AuditEventType, NoticeWrite, serialize_event_data
from bank.common.keys import (
    hash_key_material,
    require_service_keys_present,
)
from bank.common.store import InMemoryBackend, StorageBackend, StorageTransaction

CORE_METADATA = MetaData()
REVOKED_CACHE_TTL_SECONDS = 2.0
OUTBOX_CLAIM_LEASE_SECONDS = 30.0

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
    Column("idempotency_key", String(128), nullable=False),
    Column("start_date", String(32), nullable=False),
    Column("end_date", String(32), nullable=False),
    Column("days", Integer, nullable=False),
    Column("receipt", JSON, nullable=True),
    Column("created_at", String(64), nullable=False),
    UniqueConstraint("customer_id", "idempotency_key", name="uq_mail_hold_idempotency"),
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
    UniqueConstraint("jti", "step", name="uq_idempotency_jti_step"),
)

OUTBOX_EVENTS_TABLE = Table(
    "outbox_events",
    CORE_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("kind", String(32), nullable=False),  # "notice" | "receipt_event"
    Column("dedupe_key", String(128), nullable=False, unique=True),
    Column("request_id", String(64), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("claimed_at", String(64), nullable=True),
    Column("delivered_at", String(64), nullable=True),
    Column("created_at", String(64), nullable=False),
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class RevocationLookupError(RuntimeError):
    """Raised when the Control Plane revocation endpoint is missing or returns non-2xx."""


class CoreStore:
    """Persistence and typed HTTP client bridge for simulated Core Banking (`:8020`)."""

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        customers_path: Path | None = None,
        records_url: str | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
        revoked_cache_ttl: float = REVOKED_CACHE_TTL_SECONDS,
    ) -> None:
        self.backend: StorageBackend = backend or InMemoryBackend(CORE_METADATA)
        self.customers_path = customers_path
        self._revoked_cache_ttl = revoked_cache_ttl
        self._revoked_hashes: set[str] = set()
        self._revoked_expires_at: float = 0.0

        has_records = bool(records_client is not None or records_url)
        self._records_client: RecordsClient | None = (
            RecordsClient.coerce(
                records_client,
                base_url=records_url,
                caller_service="core",
            )
            if has_records
            else None
        )

        has_cp = bool(control_plane_client is not None or control_plane_url)
        self._control_plane_client: ControlPlaneClient | None = (
            ControlPlaneClient.coerce(
                control_plane_client,
                base_url=control_plane_url,
                caller_service="core",
            )
            if has_cp
            else None
        )
        self._seeded = False

    @property
    def records_client(self) -> RecordsClient | None:
        return self._records_client

    @records_client.setter
    def records_client(self, value: RecordsClient | httpx.AsyncClient | None) -> None:
        self._records_client = (
            RecordsClient.coerce(value, caller_service="core") if value is not None else None
        )

    @property
    def control_plane_client(self) -> ControlPlaneClient | None:
        return self._control_plane_client

    @control_plane_client.setter
    def control_plane_client(self, value: ControlPlaneClient | httpx.AsyncClient | None) -> None:
        self._revoked_expires_at = 0.0
        self._control_plane_client = (
            ControlPlaneClient.coerce(value, caller_service="core") if value is not None else None
        )

    def _require_records_client(self) -> RecordsClient:
        client = self._records_client
        if client is None:
            msg = "CoreStore requires a records_client (fail-closed audit requirement)"
            raise RuntimeError(msg)
        return client

    async def initialize(self, *, seed: bool = True) -> None:
        require_service_keys_present(
            public_keys=("web_identity", "control_plane_approval"),
            need_service_keys=True,
            need_agent_keys=True,
        )
        self._require_records_client()
        await self.backend.initialize()
        if seed and not self._seeded:
            from bank.core.seed import seed_core_from_yaml

            await seed_core_from_yaml(self, self.customers_path)
            self._seeded = True

    async def close(self) -> None:
        rec_client = self._records_client
        if rec_client is not None:
            await rec_client.aclose()
        if self._control_plane_client is not None:
            await self._control_plane_client.aclose()
        await self.backend.close()

    async def is_key_revoked(self, raw_key: str) -> bool:
        """Check whether `raw_key` (matched by SHA-256 hash) is revoked; fail closed on errors."""
        if self._control_plane_client is None:
            msg = "Control plane client not configured for revocation check"
            raise RevocationLookupError(msg)

        now = time.monotonic()
        if now >= self._revoked_expires_at:
            try:
                self._revoked_hashes = await self._control_plane_client.get_revoked_key_hashes(
                    caller_service="core"
                )
            except ServiceClientError as exc:
                raise RevocationLookupError(str(exc)) from exc
            self._revoked_expires_at = now + self._revoked_cache_ttl

        return hash_key_material(raw_key) in self._revoked_hashes

    async def record_event(
        self,
        *,
        request_id: str,
        event_type: AuditEventType,
        actor_kind: str = "service",
        actor_id: str = "core",
        data: BaseModel | Mapping[str, Any],
        conversation_id: str = "conv_system",
        identity_token: str | None = None,
    ) -> None:
        """Write a `receipt` or `blocked_attempt` event via `RecordsClient`."""
        del actor_kind, actor_id
        payload = AuditEventCreate(
            request_id=request_id,
            conversation_id=conversation_id,
            type=event_type,
            data=serialize_event_data(data),
        )
        await self._require_records_client().append_event(
            payload,
            caller_service="core",
            identity_token=identity_token,
        )

    async def send_notice(self, notice_payload: Mapping[str, Any]) -> None:
        """Emit a customer notice via `RecordsClient`."""
        await self._require_records_client().add_notice(
            NoticeWrite.model_validate(dict(notice_payload)),
            caller_service="core",
        )

    @staticmethod
    async def enqueue_outbox_in_tx(
        tx: StorageTransaction,
        *,
        kind: str,
        dedupe_key: str,
        request_id: str,
        payload: Mapping[str, Any],
    ) -> None:
        """Persist a post-commit audit/notice item inside the mutating DB transaction."""
        existing = await tx.select_one("outbox_events", where={"dedupe_key": dedupe_key})
        if existing is not None:
            return
        await tx.insert_row(
            "outbox_events",
            {
                "kind": kind,
                "dedupe_key": dedupe_key,
                "request_id": request_id,
                "payload": dict(payload),
                "claimed_at": None,
                "delivered_at": None,
                "created_at": utc_now_iso(),
            },
        )

    @staticmethod
    def _is_claim_active(claimed_at: Any, now_ts: float) -> bool:
        raw = str(claimed_at or "").strip()
        if not raw:
            return False
        try:
            claimed_ts = float(raw.split(":", 1)[0])
        except ValueError:
            return True
        return (now_ts - claimed_ts) < OUTBOX_CLAIM_LEASE_SECONDS

    async def _claim_pending_outbox(self) -> tuple[str, list[dict[str, Any]]]:
        now_ts = time.time()
        claim_token = f"{now_ts:.6f}:{uuid.uuid4().hex[:12]}"
        claimed: list[dict[str, Any]] = []
        async with self.backend.transaction() as tx:
            pending = await tx.select_rows(
                "outbox_events", where={"delivered_at": None}, order_by="id"
            )
            for row in pending:
                if self._is_claim_active(row.get("claimed_at"), now_ts):
                    continue
                updated = await tx.update_rows(
                    "outbox_events",
                    where={
                        "id": row["id"],
                        "claimed_at": row.get("claimed_at"),
                        "delivered_at": None,
                    },
                    values={"claimed_at": claim_token},
                )
                if updated == 1:
                    claimed.append(dict(row))
        return claim_token, claimed

    async def _release_outbox_claims(self, claim_token: str, row_ids: list[int]) -> None:
        if not row_ids:
            return
        async with self.backend.transaction() as tx:
            for row_id in row_ids:
                await tx.update_rows(
                    "outbox_events",
                    where={"id": row_id, "claimed_at": claim_token, "delivered_at": None},
                    values={"claimed_at": None},
                )

    async def flush_outbox(self) -> int:
        """Atomically claim and deliver pending transactional outbox items to Records."""
        claim_token, claimed = await self._claim_pending_outbox()
        if not claimed:
            return 0
        delivered = 0
        remaining_ids = [int(r["id"]) for r in claimed]
        try:
            for row in claimed:
                kind = str(row.get("kind") or "")
                payload = dict(row.get("payload") or {})
                if kind == "notice":
                    await self.send_notice(payload)
                elif kind == "receipt_event":
                    await self.record_event(
                        request_id=str(row.get("request_id") or "req_core"),
                        event_type="receipt",
                        data=payload,
                    )
                await self.backend.update_rows(
                    "outbox_events",
                    where={"id": row["id"], "claimed_at": claim_token},
                    values={"delivered_at": utc_now_iso(), "claimed_at": None},
                )
                remaining_ids.remove(int(row["id"]))
                delivered += 1
        except BaseException:
            await self._release_outbox_claims(claim_token, remaining_ids)
            raise
        return delivered
