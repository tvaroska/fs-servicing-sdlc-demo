"""SQLAlchemy 2.0 Core schema and `RecordsStore` over `StorageBackend` (Build Plan §2.6, §3.1)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Boolean, Column, Integer, MetaData, String, Table, Text

from bank.common.canonical import (
    hmac_customer_id,
    pseudonymize_audit_data,
    sha256_canonical,
)
from bank.common.events import (
    AuditEventCreate,
    EventActor,
    NoticeSentEventData,
)
from bank.common.keys import REPO_ROOT, require_service_keys_present
from bank.common.policy import load_policy_config
from bank.common.store import InMemoryBackend, StorageBackend
from bank.records.anchor import verify_anchors_against_events
from bank.records.chain import (
    GENESIS_HASH,
    TABLE_SIGNED_FIELDS,
    compute_event_hash,
    compute_notice_body_hash,
    compute_prompt_hash,
    compute_side_table_summaries,
    compute_table_row_hash,
    sign_event_hash,
    verify_event_chain,
    verify_signed_table_rows,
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
    Column("prompt_hash", String(64), nullable=False),
    Column("row_hash", String(64), nullable=False),
    Column("sig", Text, nullable=False),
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
    Column("row_hash", String(64), nullable=False),
    Column("sig", Text, nullable=False),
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
    Column("row_hash", String(64), nullable=False),
    Column("sig", Text, nullable=False),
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
    Column("row_hash", String(64), nullable=False),
    Column("sig", Text, nullable=False),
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
    Column("body_hash", String(64), nullable=False),
    Column("row_hash", String(64), nullable=False),
    Column("sig", Text, nullable=False),
)

RETENTION_PURGES_TABLE = Table(
    "retention_purges",
    RECORDS_METADATA,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", String(64), nullable=False),
    Column("cutoff", String(64), nullable=False),
    Column("purged_count", Integer, nullable=False),
    Column("row_hash", String(64), nullable=False),
    Column("sig", Text, nullable=False),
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

_OTP_DIGITS_RE = re.compile(r"\b\d{6}\b")


def _default_policy_hash() -> str:
    policy_file = REPO_ROOT / "config" / "policy.yaml"
    if policy_file.is_file():
        return load_policy_config(policy_file).policy_hash
    return sha256_canonical({})


def _build_default_versions() -> dict[str, Any]:
    return {
        "policy_hash": _default_policy_hash(),
        "model_alias": "fs-default",
        "model_upstream": "none",
        "agent_cards": {},
        "image_digests": {},
    }


def _redact_staff_notice(row: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(row)
    body = str(item.get("body") or "")
    subject = str(item.get("subject") or "")
    if "code" in subject.lower() or "code" in body.lower():
        item["body"] = _OTP_DIGITS_RE.sub("[REDACTED]", body)
    return item


class RecordsStore:
    """Append-only store for signed audit events, call logs, notices, and anchors."""

    def __init__(
        self,
        backend: StorageBackend | None = None,
        *,
        anchor_path: Path | None = None,
        private_key_pem: bytes | None = None,
        public_key_pem: bytes | None = None,
        customer_hmac_secret: str | None = None,
        version_provider: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.backend: StorageBackend = backend or InMemoryBackend(RECORDS_METADATA)
        self._anchor_path = anchor_path
        self._private_key_pem = private_key_pem
        self._public_key_pem = public_key_pem
        self._customer_hmac_secret = customer_hmac_secret
        self._version_provider = version_provider
        self._clock = clock
        self._append_lock = asyncio.Lock()

    def now_utc(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(UTC)

    def _now_iso(self) -> str:
        return self.now_utc().astimezone(UTC).isoformat().replace("+00:00", "Z")

    def _pseudonymize_customer(self, customer_id: str) -> str:
        if not customer_id:
            return ""
        return hmac_customer_id(customer_id, secret=self._customer_hmac_secret)

    @property
    def anchor_path(self) -> Path | None:
        return self._anchor_path

    @property
    def public_key_pem(self) -> bytes | None:
        return self._public_key_pem

    @property
    def has_version_provider(self) -> bool:
        return self._version_provider is not None

    def set_version_provider(self, provider: Callable[[], Awaitable[dict[str, Any]]]) -> None:
        """Attach an async catalog/policy version provider for automatic event stamping."""
        self._version_provider = provider

    async def initialize(self) -> None:
        if self._private_key_pem is None or self._public_key_pem is None:
            require_service_keys_present(
                private_keys=("records_signing",),
                public_keys=("records_signing",),
                need_service_keys=True,
                need_customer_hmac_key=self._customer_hmac_secret is None,
            )
        await self.backend.initialize()

    async def close(self) -> None:
        await self.backend.close()

    async def _insert_signed_row(
        self,
        table_name: str,
        unsigned_values: Mapping[str, Any],
    ) -> dict[str, Any]:
        async with self.backend.transaction() as tx:
            inserted = await tx.insert_row(
                table_name,
                {
                    **unsigned_values,
                    "row_hash": GENESIS_HASH,
                    "sig": "pending",
                },
            )
            row_hash = compute_table_row_hash(table_name, inserted)
            sig = sign_event_hash(row_hash, private_key_pem=self._private_key_pem)
            await tx.update_rows(
                table_name,
                where={"id": inserted["id"]},
                values={"row_hash": row_hash, "sig": sig},
            )
            inserted["row_hash"] = row_hash
            inserted["sig"] = sig
            return inserted

    async def append_event(
        self,
        payload: AuditEventCreate | Mapping[str, Any],
        *,
        bound_actor: EventActor | None = None,
        caller_service: str | None = None,
    ) -> dict[str, Any]:
        """Validate, pseudonymize customer IDs, bind server `actor`/`at`, hash-chain, and sign."""
        model = (
            payload
            if isinstance(payload, AuditEventCreate)
            else AuditEventCreate.model_validate(payload)
        )
        forbidden = FORBIDDEN_FREE_TEXT_KEYS.intersection(model.data.keys())
        if forbidden:
            msg = f"Event data must not hold customer free text (found keys {sorted(forbidden)})"
            raise ValueError(msg)

        effective_actor = bound_actor or model.actor or EventActor(kind="service", id="records")
        if effective_actor.kind == "customer":
            effective_actor = EventActor(
                kind="customer",
                id=self._pseudonymize_customer(effective_actor.id),
            )
        safe_data = pseudonymize_audit_data(
            dict(model.data),
            secret=self._customer_hmac_secret,
        )

        caller_versions = dict(model.versions or {})
        caller_policy_hash = str(caller_versions.get("policy_hash") or "").strip()
        provider_versions: dict[str, Any] = {}
        if self._version_provider is not None:
            provider_versions = await self._version_provider()
        merged_versions = {
            **_build_default_versions(),
            **provider_versions,
        }
        is_policy_authority = caller_service == "control_plane" or (
            caller_service is None
            and effective_actor.kind == "service"
            and effective_actor.id == "control_plane"
        )
        if is_policy_authority and caller_policy_hash and caller_policy_hash != "default":
            merged_versions["policy_hash"] = caller_policy_hash
        async with self._append_lock, self.backend.transaction() as tx:
            req_mc = await tx.select_rows(
                "model_calls",
                where={"request_id": model.request_id},
                order_by="id",
                descending=True,
                limit=1,
            )
            if req_mc:
                merged_versions["model_alias"] = str(req_mc[0].get("model_alias") or "fs-default")
                merged_versions["model_upstream"] = str(req_mc[0].get("model_upstream") or "none")
            existing = await tx.select_rows(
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

            at_str = self._now_iso()
            unsigned_row: dict[str, Any] = {
                "seq": next_seq,
                "at": at_str,
                "request_id": model.request_id,
                "conversation_id": model.conversation_id,
                "trace_id": model.trace_id,
                "type": model.type,
                "actor": effective_actor.model_dump(mode="json"),
                "data": safe_data,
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
            return await tx.insert_row("events", full_row)

    async def log_model_call(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        prompts = payload.get("prompt_messages")
        resp_text = (
            str(payload["response_text"]) if payload.get("response_text") is not None else None
        )
        prompt_hash = compute_prompt_hash(prompts, resp_text)
        row = {
            "at": self._now_iso(),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "trace_id": str(payload.get("trace_id") or ""),
            "agent": str(payload.get("agent") or "unknown"),
            "model_alias": str(payload.get("model_alias") or "fs-default"),
            "model_upstream": str(payload.get("model_upstream") or "scripted"),
            "prompt_messages": prompts,
            "response_text": resp_text,
            "tool_calls": [str(t) for t in (payload.get("tool_calls") or [])],
            "status": str(payload.get("status") or "success"),
            "purged": False,
            "prompt_hash": prompt_hash,
        }
        return await self._insert_signed_row("model_calls", row)

    async def log_outside_call(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raw_fields = payload.get("field_names") or []
        if not isinstance(raw_fields, list) or not all(isinstance(f, str) for f in raw_fields):
            msg = "outside_calls.field_names must be a list of field name strings"
            raise ValueError(msg)
        vcid = str(payload.get("vendor_call_id") or payload.get("vcall_id") or "")
        row = {
            "at": self._now_iso(),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "trace_id": str(payload.get("trace_id") or ""),
            "source_agent": str(payload.get("source_agent") or "egress"),
            "destination": str(payload.get("destination") or "unknown"),
            "vendor_call_id": vcid,
            "field_names": sorted(set(raw_fields)),
            "status_code": int(payload.get("status_code") or 200),
        }
        return await self._insert_signed_row("outside_calls", row)

    async def log_agent_outbound(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        row = {
            "at": self._now_iso(),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "trace_id": str(payload.get("trace_id") or ""),
            "agent": str(payload.get("agent") or "unknown"),
            "task_id": str(payload.get("task_id") or ""),
            "mode": str(payload.get("mode") or "prepare"),
            "skill": str(payload.get("skill") or ""),
            "status": str(payload.get("status") or "ok"),
        }
        return await self._insert_signed_row("agent_outbound", row)

    async def log_agent_inbound(
        self,
        payload: Mapping[str, Any],
        *,
        bound_agent: str | None = None,
    ) -> dict[str, Any]:
        row = {
            "at": self._now_iso(),
            "request_id": str(payload.get("request_id") or "req_unknown"),
            "conversation_id": str(payload.get("conversation_id") or "conv_unknown"),
            "agent": bound_agent or str(payload.get("agent") or "unknown"),
            "task_id": str(payload.get("task_id") or ""),
            "mode": str(payload.get("mode") or "prepare"),
            "skill": str(payload.get("skill") or ""),
            "status": str(payload.get("status") or "ok"),
        }
        return await self._insert_signed_row("agent_inbound", row)

    async def add_notice(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from bank.common.ids import new_notice_id

        notice_id = str(payload.get("notice_id") or new_notice_id())
        if payload.get("notice_id"):
            existing = await self.backend.select_one("notices", where={"notice_id": notice_id})
            if existing is not None:
                return dict(existing)
        request_id = str(payload.get("request_id") or "req_system")
        raw_customer_id = str(payload.get("customer_id") or "")
        pseudo_customer = self._pseudonymize_customer(raw_customer_id)
        channel = str(payload.get("channel") or "mail")
        destination = str(payload.get("destination") or "")
        subject = str(payload.get("subject") or "Springfield Savings Notice")
        body = str(payload.get("body") or "")
        if channel in {"sms", "phone"} and _OTP_DIGITS_RE.search(body):
            msg = "One-time verification codes must never be stored in records notice bodies"
            raise ValueError(msg)
        at_str = self._now_iso()

        row = await self._insert_signed_row(
            "notices",
            {
                "notice_id": notice_id,
                "at": at_str,
                "request_id": request_id,
                "customer_id": pseudo_customer,
                "channel": channel,
                "destination": destination,
                "subject": subject,
                "body": body,
                "body_hash": compute_notice_body_hash(body),
            },
        )
        await self.append_event(
            AuditEventCreate(
                request_id=request_id,
                type="notice_sent",
                data=NoticeSentEventData(
                    notice_id=notice_id,
                    customer_id=pseudo_customer,
                    channel=channel,
                    subject=subject,
                ).model_dump(mode="json"),
            ),
            bound_actor=EventActor(kind="service", id="records"),
        )
        return row

    async def list_notices(
        self,
        customer_id: str | None = None,
        *,
        for_staff: bool = False,
    ) -> list[dict[str, Any]]:
        where = {"customer_id": self._pseudonymize_customer(customer_id)} if customer_id else None
        rows = await self.backend.select_rows("notices", where=where, order_by="id")
        if for_staff:
            return [_redact_staff_notice(r) for r in rows]
        return rows

    async def get_chain_head(self) -> dict[str, Any]:
        """Return signed chain head `(seq, hash, sig)` plus signed side-table anchor summaries."""
        async with self._append_lock:
            events = await self.backend.select_rows("events", order_by="seq")
            table_rows_map = {
                table_name: await self.backend.select_rows(table_name, order_by="id")
                for table_name in TABLE_SIGNED_FIELDS
            }
        table_summaries = compute_side_table_summaries(table_rows_map)
        if events:
            latest = events[-1]
            return {
                "seq": int(latest["seq"]),
                "hash": str(latest["hash"]),
                "sig": str(latest["sig"]),
                "table_summaries": table_summaries,
            }
        return {
            "seq": 0,
            "hash": GENESIS_HASH,
            "sig": sign_event_hash(GENESIS_HASH, private_key_pem=self._private_key_pem),
            "table_summaries": table_summaries,
        }

    async def verify_all(self) -> dict[str, Any]:
        """Recompute event chain, verify Ed25519 signatures on all 6 tables, and check anchors."""
        events = await self.backend.select_rows("events", order_by="seq")
        chain_res = verify_event_chain(events, public_key_pem=self._public_key_pem)

        table_errors: dict[str, list[str]] = {}
        table_rows_map: dict[str, list[dict[str, Any]]] = {}
        all_errors: list[str] = list(chain_res.get("errors") or [])
        checked_rows = len(events)
        for table_name in TABLE_SIGNED_FIELDS:
            rows = await self.backend.select_rows(table_name, order_by="id")
            table_rows_map[table_name] = rows
            checked_rows += len(rows)
            errs = verify_signed_table_rows(
                table_name,
                rows,
                public_key_pem=self._public_key_pem,
            )
            if errs:
                table_errors[table_name] = errs
                all_errors.extend(errs)

        anchor_res = verify_anchors_against_events(
            events,
            table_rows_map=table_rows_map,
            anchor_path=self._anchor_path,
            public_key_pem=self._public_key_pem,
            now=self.now_utc(),
        )
        valid = bool(len(all_errors) == 0 and anchor_res["anchors_valid"])
        return {
            **chain_res,
            **anchor_res,
            "checked": checked_rows,
            "errors": all_errors,
            "table_errors": table_errors,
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
        notices = [
            _redact_staff_notice(n)
            for n in await self.backend.select_rows(
                "notices",
                where={"request_id": request_id},
                order_by="id",
            )
        ]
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

    async def export_all(self, *, viewer_role: str = "auditor") -> dict[str, Any]:
        """Export all ledger tables (with role-scoped prompt redaction) for `auditor_check`."""
        events = await self.backend.select_rows("events", order_by="seq")
        raw_model_calls = await self.backend.select_rows("model_calls", order_by="id")
        can_read_prompts = viewer_role in {"risk", "auditor", "service_auditor"}
        model_calls: list[dict[str, Any]] = []
        for mc in raw_model_calls:
            item = dict(mc)
            if not can_read_prompts or item.get("purged"):
                item["prompt_messages"] = None
                item["response_text"] = None
            model_calls.append(item)

        outside_calls = await self.backend.select_rows("outside_calls", order_by="id")
        agent_outbound = await self.backend.select_rows("agent_outbound", order_by="id")
        agent_inbound = await self.backend.select_rows("agent_inbound", order_by="id")
        notices = [
            _redact_staff_notice(n)
            for n in await self.backend.select_rows("notices", order_by="id")
        ]
        retention_purges = await self.backend.select_rows("retention_purges", order_by="id")
        verify = await self.verify_all()
        return {
            "events": events,
            "model_calls": model_calls,
            "outside_calls": outside_calls,
            "agent_outbound": agent_outbound,
            "agent_inbound": agent_inbound,
            "notices": notices,
            "retention_purges": retention_purges,
            "verify": verify,
        }
