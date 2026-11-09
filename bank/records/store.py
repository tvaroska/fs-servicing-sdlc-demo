"""SQLAlchemy 2.0 Core schema and `RecordsStore` over `StorageBackend` (Build Plan §2.6, §3.1)."""

from __future__ import annotations

import asyncio
import functools
import os
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field
from sqlalchemy import JSON, Boolean, Column, Integer, MetaData, String, Table, Text

from bank.common.canonical import sha256_canonical
from bank.common.keys import REPO_ROOT, require_service_keys_present
from bank.common.store import InMemoryBackend, StorageBackend
from bank.records.anchor import append_anchor, verify_anchors_against_events
from bank.records.chain import (
    GENESIS_HASH,
    compute_event_hash,
    sign_event_hash,
    verify_event_chain,
)

RECORDS_METADATA = MetaData()

EVENTS_TABLE = Table(
    "events",
    RECORDS_METADATA,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("at", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("trace_id", String(128), nullable=False),
    Column("type", String(64), nullable=False),
    Column("actor", JSON, nullable=False),
    Column("data", JSON, nullable=False),
    Column("versions", JSON, nullable=False),
    Column("prev_hash", String(64), nullable=False),
    Column("hash", String(64), nullable=False, unique=True),
    Column("sig", Text, nullable=False),
)

MODEL_CALLS_TABLE = Table(
    "model_calls",
    RECORDS_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("trace_id", String(128), nullable=False),
    Column("agent", String(64), nullable=False),
    Column("model_alias", String(64), nullable=False),
    Column("model_upstream", String(128), nullable=False),
    Column("prompt_messages", JSON, nullable=True),
    Column("response_text", Text, nullable=True),
    Column("tool_calls", JSON, nullable=False),
    Column("status", String(32), nullable=False),
    Column("purged", Boolean, nullable=False, default=False),
)

OUTSIDE_CALLS_TABLE = Table(
    "outside_calls",
    RECORDS_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("trace_id", String(128), nullable=False),
    Column("source_agent", String(64), nullable=False),
    Column("destination", String(128), nullable=False),
    Column("vendor_call_id", String(64), nullable=False),
    Column("field_names", JSON, nullable=False),
    Column("status_code", Integer, nullable=False),
)

AGENT_OUTBOUND_TABLE = Table(
    "agent_outbound",
    RECORDS_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("trace_id", String(128), nullable=False),
    Column("agent", String(64), nullable=False),
    Column("task_id", String(128), nullable=False),
    Column("mode", String(32), nullable=False),
    Column("skill", String(64), nullable=False),
    Column("status", String(32), nullable=False),
)

AGENT_INBOUND_TABLE = Table(
    "agent_inbound",
    RECORDS_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("conversation_id", String(64), nullable=False),
    Column("agent", String(64), nullable=False),
    Column("task_id", String(128), nullable=False),
    Column("mode", String(32), nullable=False),
    Column("skill", String(64), nullable=False),
    Column("status", String(32), nullable=False),
)

NOTICES_TABLE = Table(
    "notices",
    RECORDS_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), nullable=False, unique=True),
    Column("at", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("customer_id", String(64), nullable=False),
    Column("channel", String(32), nullable=False),
    Column("destination", String(256), nullable=False),
    Column("subject", String(256), nullable=False),
    Column("body", Text, nullable=False),
)

VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "request_started",
        "plan_made",
        "policy_decided",
        "approval_requested",
        "consent_given",
        "otp_sent",
        "otp_failed",
        "otp_locked",
        "staff_callback_logged",
        "staff_decision",
        "token_issued",
        "agent_called",
        "agent_result",
        "receipt",
        "notice_sent",
        "handoff_opened",
        "fraud_case_opened",
        "blocked_attempt",
        "catalog_registered",
        "catalog_reviewed",
        "catalog_sent_back",
        "catalog_second_approval",
        "catalog_suspended",
        "anchor_written",
    }
)

OPS_VISIBLE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "approval_requested",
        "staff_callback_logged",
        "staff_decision",
        "token_issued",
        "handoff_opened",
        "fraud_case_opened",
        "otp_locked",
    }
)

FORBIDDEN_FREE_TEXT_KEYS: frozenset[str] = frozenset(
    {"free_text", "customer_text", "user_message", "raw_prompt", "chat_message"}
)


class EventActor(BaseModel):
    """Actor descriptor on an audit trail event."""

    kind: Literal["service", "customer", "staff"]
    id: str


class AuditEventCreate(BaseModel):
    """Inbound payload for `POST /events`."""

    request_id: str
    conversation_id: str = "conv_system"
    trace_id: str = "00-00000000000000000000000000000000-0000000000000000-00"
    type: str
    actor: EventActor
    data: dict[str, Any] = Field(default_factory=dict)
    versions: dict[str, Any] = Field(default_factory=dict)
    at: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@functools.lru_cache(maxsize=1)
def _default_policy_hash() -> str:
    policy_file = REPO_ROOT / "config" / "policy.yaml"
    if policy_file.is_file():
        raw = yaml.safe_load(policy_file.read_text(encoding="utf-8")) or {}
        return f"sha256:{sha256_canonical(raw)}"
    return f"sha256:{sha256_canonical({})}"


def _build_default_versions() -> dict[str, Any]:
    return {
        "policy_hash": _default_policy_hash(),
        "model_alias": os.getenv("FS_MODEL", "fs-default"),
        "model_upstream": os.getenv("FS_MODEL_UPSTREAM", "vertex_ai/gemini-3.8-flash"),
        "agent_cards": {},
        "image_digests": {},
    }


DEFAULT_VERSIONS: dict[str, Any] = _build_default_versions()


class RecordsStore:
    """Append-only store for signed audit events, call logs, notices, and anchors."""

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        anchor_path: Path | None = None,
        private_key_pem: bytes | None = None,
        public_key_pem: bytes | None = None,
        version_provider: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self.backend: StorageBackend = backend or InMemoryBackend(RECORDS_METADATA)
        self._anchor_path = anchor_path
        self._private_key_pem = private_key_pem
        self._public_key_pem = public_key_pem
        self._version_provider = version_provider
        self._append_lock = asyncio.Lock()

    def set_version_provider(
        self, provider: Callable[[], Awaitable[dict[str, Any]]]
    ) -> None:
        """Attach an async catalog/policy version provider for automatic event stamping."""
        self._version_provider = provider

    async def initialize(self) -> None:
        if self._private_key_pem is None or self._public_key_pem is None:
            require_service_keys_present(
                private_keys=("records_signing",),
                public_keys=("records_signing",),
                need_service_keys=True,
            )
        await self.backend.initialize()

    async def close(self) -> None:
        await self.backend.close()

    async def append_event(self, payload: AuditEventCreate | Mapping[str, Any]) -> dict[str, Any]:
        """Validate, hash-chain, sign with Ed25519, and insert a new audit event."""
        model = (
            payload
            if isinstance(payload, AuditEventCreate)
            else AuditEventCreate.model_validate(payload)
        )
        if model.type not in VALID_EVENT_TYPES:
            msg = f"Unsupported audit event type: {model.type!r}"
            raise ValueError(msg)
        forbidden = FORBIDDEN_FREE_TEXT_KEYS.intersection(model.data.keys())
        if forbidden:
            msg = f"Event data must not hold customer free text (found keys {sorted(forbidden)})"
            raise ValueError(msg)

        provider_versions: dict[str, Any] = {}
        if self._version_provider is not None:
            provider_versions = await self._version_provider()
        merged_versions = {
            **_build_default_versions(),
            **provider_versions,
            **model.versions,
        }
        async with self._append_lock:
            existing = await self.backend.select_rows(
                "events",
                order_by="seq",
                descending=True,
                limit=1,
            )
            if existing:
                next_seq = int(existing[0]["seq"]) + 1
                prev_hash = str(existing[0]["hash"])
            else:
                next_seq = 1
                prev_hash = GENESIS_HASH

            at_str = model.at or _utc_now_iso()
            unsigned_row: dict[str, Any] = {
                "seq": next_seq,
                "at": at_str,
                "request_id": model.request_id,
                "conversation_id": model.conversation_id,
                "trace_id": model.trace_id,
                "type": model.type,
                "actor": model.actor.model_dump(mode="json"),
                "data": dict(model.data),
                "versions": merged_versions,
                "prev_hash": prev_hash,
            }
            event_hash = compute_event_hash(unsigned_row)
            sig = sign_event_hash(event_hash, private_key_pem=self._private_key_pem)
            full_row = {
                **unsigned_row,
                "hash": event_hash,
                "sig": sig,
            }
            return await self.backend.insert_row("events", full_row)

    async def log_model_call(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        row = {
            "at": str(payload.get("at") or _utc_now_iso()),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "trace_id": str(payload.get("trace_id") or ""),
            "agent": str(payload.get("agent") or "unknown"),
            "model_alias": str(payload.get("model_alias") or "fs-default"),
            "model_upstream": str(payload.get("model_upstream") or "scripted"),
            "prompt_messages": payload.get("prompt_messages"),
            "response_text": payload.get("response_text"),
            "tool_calls": list(payload.get("tool_calls") or []),
            "status": str(payload.get("status") or "success"),
            "purged": bool(payload.get("purged", False)),
        }
        return await self.backend.insert_row("model_calls", row)

    async def log_outside_call(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raw_fields = payload.get("field_names") or []
        if not isinstance(raw_fields, list) or not all(isinstance(f, str) for f in raw_fields):
            msg = "outside_calls.field_names must be a list of field name strings"
            raise ValueError(msg)
        row = {
            "at": str(payload.get("at") or _utc_now_iso()),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "trace_id": str(payload.get("trace_id") or ""),
            "source_agent": str(payload.get("source_agent") or "unknown"),
            "destination": str(payload.get("destination") or "unknown"),
            "vendor_call_id": str(payload.get("vendor_call_id") or ""),
            "field_names": sorted(set(raw_fields)),
            "status_code": int(payload.get("status_code") or 200),
        }
        return await self.backend.insert_row("outside_calls", row)

    async def log_agent_outbound(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        row = {
            "at": str(payload.get("at") or _utc_now_iso()),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "trace_id": str(payload.get("trace_id") or ""),
            "agent": str(payload.get("agent") or "unknown"),
            "task_id": str(payload.get("task_id") or ""),
            "mode": str(payload.get("mode") or "prepare"),
            "skill": str(payload.get("skill") or ""),
            "status": str(payload.get("status") or "ok"),
        }
        return await self.backend.insert_row("agent_outbound", row)

    async def log_agent_inbound(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        row = {
            "at": str(payload.get("at") or _utc_now_iso()),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "agent": str(payload.get("agent") or "unknown"),
            "task_id": str(payload.get("task_id") or ""),
            "mode": str(payload.get("mode") or "prepare"),
            "skill": str(payload.get("skill") or ""),
            "status": str(payload.get("status") or "ok"),
        }
        return await self.backend.insert_row("agent_inbound", row)

    async def add_notice(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from bank.common.ids import new_notice_id

        notice_id = str(payload.get("notice_id") or new_notice_id())
        request_id = str(payload.get("request_id") or "req_system")
        customer_id = str(payload.get("customer_id") or "")
        channel = str(payload.get("channel") or "mail")
        destination = str(payload.get("destination") or "")
        subject = str(payload.get("subject") or "Springfield Savings Notice")
        body = str(payload.get("body") or "")
        at_str = str(payload.get("at") or _utc_now_iso())

        row = await self.backend.insert_row(
            "notices",
            {
                "notice_id": notice_id,
                "at": at_str,
                "request_id": request_id,
                "customer_id": customer_id,
                "channel": channel,
                "destination": destination,
                "subject": subject,
                "body": body,
            },
        )
        await self.append_event(
            AuditEventCreate(
                request_id=request_id,
                type="notice_sent",
                actor=EventActor(kind="service", id="records"),
                data={
                    "notice_id": notice_id,
                    "customer_id": customer_id,
                    "channel": channel,
                    "subject": subject,
                },
                at=at_str,
            )
        )
        return row

    async def list_notices(self, customer_id: str | None = None) -> list[dict[str, Any]]:
        where = {"customer_id": customer_id} if customer_id else None
        return await self.backend.select_rows("notices", where=where, order_by="id")

    async def write_anchor(self) -> dict[str, Any]:
        """Write the current chain head to `anchors.log` and record `anchor_written`."""
        events = await self.backend.select_rows("events", order_by="seq")
        if events:
            latest = events[-1]
            seq = int(latest["seq"])
            head_hash = str(latest["hash"])
            sig = str(latest["sig"])
        else:
            seq = 0
            head_hash = GENESIS_HASH
            sig = sign_event_hash(GENESIS_HASH, private_key_pem=self._private_key_pem)

        anchor_entry = append_anchor(
            seq=seq,
            head_hash=head_hash,
            sig=sig,
            anchor_path=self._anchor_path,
        )
        await self.append_event(
            AuditEventCreate(
                request_id="req_anchor",
                type="anchor_written",
                actor=EventActor(kind="service", id="records"),
                data={"anchored_seq": seq, "anchored_hash": head_hash},
            )
        )
        return anchor_entry

    async def verify_all(self) -> dict[str, Any]:
        """Recompute the full hash chain, verify Ed25519 signatures, and check anchors."""
        events = await self.backend.select_rows("events", order_by="seq")
        chain_res = verify_event_chain(events, public_key_pem=self._public_key_pem)
        anchor_res = verify_anchors_against_events(events, anchor_path=self._anchor_path)
        valid = bool(chain_res["valid"] and anchor_res["anchors_valid"])
        return {
            **chain_res,
            **anchor_res,
            "valid": valid,
        }

    async def get_request_timeline(
        self,
        request_id: str,
        *,
        viewer_role: str = "auditor",
    ) -> dict[str, Any]:
        """Return the complete timeline for `request_id`, filtered by `viewer_role`."""
        events = await self.backend.select_rows(
            "events",
            where={"request_id": request_id},
            order_by="seq",
        )
        if viewer_role == "ops":
            events = [e for e in events if e.get("type") in OPS_VISIBLE_EVENT_TYPES]

        model_calls = await self.backend.select_rows(
            "model_calls",
            where={"request_id": request_id},
            order_by="id",
        )
        can_read_prompts = viewer_role in {"risk", "auditor"}
        filtered_model_calls: list[dict[str, Any]] = []
        for mc in model_calls:
            item = dict(mc)
            if not can_read_prompts or item.get("purged"):
                item["prompt_messages"] = None
                item["response_text"] = None
            filtered_model_calls.append(item)

        outside_calls = await self.backend.select_rows(
            "outside_calls",
            where={"request_id": request_id},
            order_by="id",
        )
        agent_outbound = await self.backend.select_rows(
            "agent_outbound",
            where={"request_id": request_id},
            order_by="id",
        )
        agent_inbound = await self.backend.select_rows(
            "agent_inbound",
            where={"request_id": request_id},
            order_by="id",
        )
        notices = await self.backend.select_rows(
            "notices",
            where={"request_id": request_id},
            order_by="id",
        )
        return {
            "request_id": request_id,
            "viewer_role": viewer_role,
            "events": events,
            "model_calls": filtered_model_calls,
            "outside_calls": outside_calls,
            "agent_outbound": agent_outbound,
            "agent_inbound": agent_inbound,
            "notices": notices,
        }

    async def export_all(self) -> dict[str, Any]:
        """Export all ledger tables and verification status for `auditor_check`."""
        events = await self.backend.select_rows("events", order_by="seq")
        model_calls = await self.backend.select_rows("model_calls", order_by="id")
        outside_calls = await self.backend.select_rows("outside_calls", order_by="id")
        agent_outbound = await self.backend.select_rows("agent_outbound", order_by="id")
        agent_inbound = await self.backend.select_rows("agent_inbound", order_by="id")
        notices = await self.backend.select_rows("notices", order_by="id")
        verify = await self.verify_all()
        return {
            "events": events,
            "model_calls": model_calls,
            "outside_calls": outside_calls,
            "agent_outbound": agent_outbound,
            "agent_inbound": agent_inbound,
            "notices": notices,
            "verify": verify,
        }
