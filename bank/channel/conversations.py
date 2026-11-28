"""SQLAlchemy 2.0 Core conversation store with 30-minute idle TTL (Build Plan §3.6)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Column, Integer, MetaData, String, Table

from bank.common.ids import new_conversation_id, new_request_id
from bank.common.keys import require_service_keys_present
from bank.common.store import InMemoryBackend, StorageBackend

CHANNEL_METADATA = MetaData()

CONVERSATION_IDLE_TTL_SECONDS = 1800

CONVERSATIONS_TABLE = Table(
    "conversations",
    CHANNEL_METADATA,
    Column("conversation_id", String(64), primary_key=True),
    Column("customer_id", String(64), nullable=False),
    Column("active_task_id", String(128), nullable=True),
    Column("latest_request_id", String(64), nullable=False),
    Column("pending_approval_id", String(64), nullable=True),
    Column("created_at_epoch", Integer, nullable=False),
    Column("updated_at_epoch", Integer, nullable=False),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
)

CONVERSATION_UPDATES_TABLE = Table(
    "conversation_updates",
    CHANNEL_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("conversation_id", String(64), nullable=False),
    Column("kind", String(64), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class ConversationError(ValueError):
    """Raised when a conversation is missing, expired, or accessed by another customer."""

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class ConversationStore:
    """Persistent store for customer conversations and update events over `StorageBackend`."""

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        idle_ttl_seconds: int = CONVERSATION_IDLE_TTL_SECONDS,
    ) -> None:
        self.backend: StorageBackend = backend or InMemoryBackend(CHANNEL_METADATA)
        self.idle_ttl_seconds = idle_ttl_seconds

    async def initialize(self) -> None:
        require_service_keys_present(
            public_keys=("web_identity",),
            need_service_keys=True,
        )
        await self.backend.initialize()

    async def close(self) -> None:
        await self.backend.close()

    async def create_conversation(
        self,
        customer_id: str,
        *,
        conversation_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        conv_id = conversation_id or new_conversation_id()
        now_ts = int(now if now is not None else time.time())
        now_iso = utc_now_iso()
        req_id = new_request_id()
        row = await self.backend.insert_row(
            "conversations",
            {
                "conversation_id": conv_id,
                "customer_id": customer_id,
                "active_task_id": None,
                "latest_request_id": req_id,
                "pending_approval_id": None,
                "created_at_epoch": now_ts,
                "updated_at_epoch": now_ts,
                "created_at": now_iso,
                "updated_at": now_iso,
            },
        )
        return dict(row)

    async def get_conversation_for_customer(
        self,
        conversation_id: str,
        customer_id: str,
        *,
        now: int | None = None,
    ) -> dict[str, Any]:
        row = await self.backend.select_one(
            "conversations", where={"conversation_id": conversation_id}
        )
        if row is None:
            raise ConversationError(
                "conversation_not_found",
                f"Conversation {conversation_id!r} not found",
                status_code=404,
            )
        if str(row["customer_id"]) != customer_id:
            raise ConversationError(
                "customer_scope_mismatch",
                f"Conversation {conversation_id!r} does not belong to {customer_id}",
                status_code=403,
            )
        now_ts = int(now if now is not None else time.time())
        updated_epoch = int(row.get("updated_at_epoch") or 0)
        if now_ts - updated_epoch > self.idle_ttl_seconds:
            raise ConversationError(
                "conversation_expired",
                f"Conversation {conversation_id!r} expired after {self.idle_ttl_seconds}s idle TTL",
                status_code=410,
            )
        return dict(row)

    async def touch_conversation(
        self,
        conversation_id: str,
        *,
        active_task_id: str | None = "__unchanged__",
        latest_request_id: str | None = None,
        pending_approval_id: str | None = "__unchanged__",
        now: int | None = None,
    ) -> dict[str, Any]:
        now_ts = int(now if now is not None else time.time())
        values: dict[str, Any] = {
            "updated_at_epoch": now_ts,
            "updated_at": utc_now_iso(),
        }
        if active_task_id != "__unchanged__":
            values["active_task_id"] = active_task_id
        if latest_request_id is not None:
            values["latest_request_id"] = latest_request_id
        if pending_approval_id != "__unchanged__":
            values["pending_approval_id"] = pending_approval_id

        await self.backend.update_rows(
            "conversations",
            where={"conversation_id": conversation_id},
            values=values,
        )
        updated = await self.backend.select_one(
            "conversations", where={"conversation_id": conversation_id}
        )
        return dict(updated or {})

    async def claim_pending_approval(
        self,
        conversation_id: str,
        approval_id: str,
        *,
        now: int | None = None,
    ) -> bool:
        """Atomically claim `pending_approval_id` once so concurrent resumes cannot double-run."""
        now_ts = int(now if now is not None else time.time())
        async with self.backend.transaction() as tx:
            row = await tx.select_one("conversations", where={"conversation_id": conversation_id})
            if row is None or str(row.get("pending_approval_id") or "") != approval_id:
                return False
            await tx.update_rows(
                "conversations",
                where={"conversation_id": conversation_id},
                values={
                    "pending_approval_id": None,
                    "updated_at_epoch": now_ts,
                    "updated_at": utc_now_iso(),
                },
            )
            return True

    async def append_update(
        self,
        conversation_id: str,
        *,
        kind: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return await self.backend.insert_row(
            "conversation_updates",
            {
                "conversation_id": conversation_id,
                "kind": kind,
                "payload": dict(payload),
                "created_at": utc_now_iso(),
            },
        )

    async def list_updates(self, conversation_id: str) -> list[dict[str, Any]]:
        return await self.backend.select_rows(
            "conversation_updates",
            where={"conversation_id": conversation_id},
            order_by="id",
        )
