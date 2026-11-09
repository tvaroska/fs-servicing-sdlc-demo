"""Dynamic `ServicingToolset(BaseToolset)` and `find_account` (Build Plan §4.1, `ADR-007`)."""

from __future__ import annotations

import inspect
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.tool_context import ToolContext

from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY, HEADER_REQUEST_ID
from bank.common.keys import load_agent_keys
from bank.common.servicing import dict_to_agent_card, extract_servicing_extension
from bank.control_plane.store import ControlPlaneStore
from bank.core.handles import get_customer_handles
from bank.core.store import CoreStore
from bank.records.store import AuditEventCreate, EventActor, RecordsStore

DEFAULT_CONTROL_PLANE_URL = "http://localhost:8000"
DEFAULT_CORE_URL = "http://localhost:8020"
CATALOG_CACHE_TTL_SECONDS = 2.0

FORBIDDEN_TOOL_PARAMS: frozenset[str] = frozenset(
    {"customer_id", "confirmed", "already_funded", "approval_token", "identity_token"}
)

ToolDispatchFn = Callable[
    [str, str, str, dict[str, Any], ToolContext | None],
    Awaitable[dict[str, Any]],
]

_JSON_TYPE_MAP: dict[str, type] = {
    "string": str,
    "number": float,
    "integer": int,
    "boolean": bool,
}


def _build_literal_type(values: list[str], fallback: type = str) -> Any:
    clean = tuple(dict.fromkeys(str(v) for v in values if str(v)))
    if not clean:
        return fallback
    return Literal[clean]


def make_servicing_skill_tool(
    *,
    agent_name: str,
    agent_url: str,
    skill_id: str,
    description: str,
    input_schema: dict[str, Any],
    account_handles: list[str],
    card_handles: list[str],
    dispatch_fn: ToolDispatchFn | None = None,
) -> FunctionTool:
    """Build an async `FunctionTool` for a catalog skill with zero identity fields in its schema."""
    properties: dict[str, Any] = dict(input_schema.get("properties") or {})
    required_set: set[str] = set(input_schema.get("required") or [])

    params: list[inspect.Parameter] = []
    annotations: dict[str, Any] = {"return": dict[str, Any]}
    doc_lines: list[str] = [description, "", "Args:"]

    sorted_props = sorted(
        properties.items(),
        key=lambda kv: (0 if kv[0] in required_set else 1, kv[0]),
    )
    for prop_name, prop_spec in sorted_props:
        if prop_name in FORBIDDEN_TOOL_PARAMS or prop_spec.get("x-internal"):
            continue

        handle_kind = prop_spec.get("x-customer-handle")
        enum_vals = prop_spec.get("enum")
        raw_type = str(prop_spec.get("type") or "string")
        py_type: Any = _JSON_TYPE_MAP.get(raw_type, str)

        if handle_kind == "account" and account_handles:
            py_type = _build_literal_type(account_handles, str)
        elif handle_kind == "card" and card_handles:
            py_type = _build_literal_type(card_handles, str)
        elif isinstance(enum_vals, list) and enum_vals:
            py_type = _build_literal_type([str(v) for v in enum_vals], str)

        is_req = prop_name in required_set
        default_val = inspect.Parameter.empty if is_req else None
        final_annotation = py_type if is_req else (py_type | None)

        params.append(
            inspect.Parameter(
                prop_name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=default_val,
                annotation=final_annotation,
            )
        )
        annotations[prop_name] = final_annotation
        prop_desc = str(prop_spec.get("description") or prop_name)
        doc_lines.append(f"    {prop_name}: {prop_desc}")

    params.append(
        inspect.Parameter(
            "tool_context",
            inspect.Parameter.KEYWORD_ONLY,
            default=None,
            annotation=ToolContext | None,
        )
    )
    annotations["tool_context"] = ToolContext | None

    async def _skill_tool(
        tool_context: ToolContext | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        clean_args = {
            k: v
            for k, v in kwargs.items()
            if v is not None and k not in FORBIDDEN_TOOL_PARAMS
        }
        if tool_context is not None:
            planned = list(tool_context.state.get("planned_calls") or [])
            planned.append(
                {
                    "skill": skill_id,
                    "agent_name": agent_name,
                    "agent_url": agent_url,
                    "values": clean_args,
                }
            )
            tool_context.state["planned_calls"] = planned
        if dispatch_fn is not None:
            return await dispatch_fn(agent_name, agent_url, skill_id, clean_args, tool_context)
        if tool_context is not None and hasattr(tool_context, "actions"):
            tool_context.actions.skip_summarization = True
        return {
            "status": "queued",
            "skill": skill_id,
            "agent": agent_name,
            "values": clean_args,
        }

    _skill_tool.__name__ = skill_id
    _skill_tool.__qualname__ = skill_id
    _skill_tool.__doc__ = "\n".join(doc_lines)
    _skill_tool.__annotations__ = annotations
    _skill_tool.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        parameters=params,
        return_annotation=dict[str, Any],
    )
    return FunctionTool(_skill_tool)


class ServicingToolset(BaseToolset):
    """Per-turn ADK `BaseToolset` reading `/catalog/approved` (2s cache) and customer handles."""

    def __init__(
        self,
        *,
        control_plane_store: ControlPlaneStore | None = None,
        control_plane_client: httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        core_store: CoreStore | None = None,
        core_client: httpx.AsyncClient | None = None,
        core_url: str | None = None,
        records_store: RecordsStore | None = None,
        dispatch_fn: ToolDispatchFn | None = None,
        cache_ttl_seconds: float = CATALOG_CACHE_TTL_SECONDS,
    ) -> None:
        super().__init__()
        self._use_invocation_cache = False
        self.control_plane_store = control_plane_store
        self.control_plane_client = control_plane_client
        self.control_plane_url = control_plane_url
        self.core_store = core_store
        self.core_client = core_client
        self.core_url = core_url
        self.records_store = records_store
        self.dispatch_fn = dispatch_fn
        self.cache_ttl_seconds = cache_ttl_seconds
        self._cached_catalog: list[dict[str, Any]] = []
        self._cache_expires_at: float = 0.0

    def clear_cache(self) -> None:
        self._cached_catalog = []
        self._cache_expires_at = 0.0

    async def _fetch_approved_catalog(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if now < self._cache_expires_at and self._cached_catalog:
            return self._cached_catalog

        rows: list[dict[str, Any]] = []
        if self.control_plane_store is not None:
            rows = await self.control_plane_store.backend.select_rows(
                "catalog",
                where={"status": "approved"},
                order_by="name",
            )
        elif self.control_plane_client is not None:
            resp = await self.control_plane_client.get("/catalog/approved")
            if resp.status_code == 200:
                payload = resp.json()
                rows = list(
                    payload.get("agents") or []
                    if isinstance(payload, dict)
                    else payload
                )
        else:
            base: str = (
                self.control_plane_url
                or os.getenv("FS_CONTROL_PLANE_URL")
                or DEFAULT_CONTROL_PLANE_URL
            )
            try:
                async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                    resp = await client.get("/catalog/approved")
                    if resp.status_code == 200:
                        payload = resp.json()
                        rows = list(
                            payload.get("agents") or []
                            if isinstance(payload, dict)
                            else payload
                        )
            except httpx.HTTPError:
                rows = []

        self._cached_catalog = rows
        self._cache_expires_at = now + self.cache_ttl_seconds
        return rows

    async def fetch_all_catalog(self) -> list[dict[str, Any]]:
        """Return all catalog rows (including `suspended`) from Control Plane."""
        if self.control_plane_store is not None:
            return await self.control_plane_store.backend.select_rows(
                "catalog",
                order_by="name",
            )
        if self.control_plane_client is not None:
            resp = await self.control_plane_client.get("/catalog")
            if resp.status_code == 200:
                payload = resp.json()
                return list(
                    payload.get("agents") or []
                    if isinstance(payload, dict)
                    else payload
                )
        base: str = (
            self.control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        try:
            async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                resp = await client.get("/catalog")
                if resp.status_code == 200:
                    payload = resp.json()
                    return list(
                        payload.get("agents") or []
                        if isinstance(payload, dict)
                        else payload
                    )
        except httpx.HTTPError:
            pass
        return []

    async def _fetch_customer_handles(
        self,
        customer_id: str | None,
        identity_token: str | None,
        request_id: str = "req_orch",
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        if not customer_id:
            return [], [], []
        if self.core_store is not None:
            data = await get_customer_handles(self.core_store, customer_id)
            acc_handles = [str(h) for h in (data.get("account_handles") or [])]
            card_handles = [str(h) for h in (data.get("card_handles") or [])]
            acc_by_handle = data.get("accounts_by_handle") or {}
            acc_list = (
                [dict(v) for v in acc_by_handle.values()]
                if isinstance(acc_by_handle, dict)
                else list(data.get("accounts") or [])
            )
            return acc_handles, card_handles, acc_list

        if not identity_token:
            return [], [], []
        agent_key = str(load_agent_keys()["orchestrator"]["key"])
        headers = {
            HEADER_AGENT_KEY: agent_key,
            HEADER_IDENTITY: identity_token,
            HEADER_REQUEST_ID: request_id,
        }
        base: str = self.core_url or os.getenv("FS_CORE_URL") or DEFAULT_CORE_URL
        try:
            if self.core_client is not None:
                resp = await self.core_client.get(
                    f"/customers/{customer_id}/handles", headers=headers
                )
            else:
                async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                    resp = await client.get(
                        f"/customers/{customer_id}/handles", headers=headers
                    )
            if resp.status_code == 200:
                data = resp.json()
                acc_handles = [str(h) for h in (data.get("account_handles") or [])]
                card_handles = [str(h) for h in (data.get("card_handles") or [])]
                acc_by_handle = data.get("accounts_by_handle") or {}
                acc_list = (
                    [dict(v) for v in acc_by_handle.values()]
                    if isinstance(acc_by_handle, dict)
                    else list(data.get("accounts") or [])
                )
                return acc_handles, card_handles, acc_list
        except httpx.HTTPError:
            pass
        return [], [], []

    def _build_find_account_tool(
        self,
        account_entries: list[dict[str, Any]],
    ) -> FunctionTool:
        async def find_account(
            description: str,
            tool_context: ToolContext | None = None,
        ) -> dict[str, Any]:
            """Resolve a natural-language account description against customer accounts.

            Args:
                description: Account description (e.g. 'checking' or 'savings ending 1002').
            """
            needle = description.strip().lower()
            for entry in account_entries:
                handle = str(entry.get("handle") or "")
                acc_type = str(entry.get("type") or "")
                last4 = str(entry.get("last4") or "")
                if (
                    needle == handle.lower()
                    or (last4 and last4 in needle)
                    or (
                        acc_type
                        and acc_type.lower() in needle
                        and "200" not in needle
                        and "300" not in needle
                    )
                ):
                    return {
                        "found": True,
                        "handle": handle,
                        "type": acc_type,
                    }

            st: Any = tool_context.state if tool_context is not None else {}
            req_id = str(st.get("request_id") or "req_orch")
            conv_id = str(st.get("conversation_id") or "conv_orch")
            cust_id = str(st.get("customer_id") or "unknown")
            if self.records_store is not None:
                await self.records_store.append_event(
                    AuditEventCreate(
                        request_id=req_id,
                        conversation_id=conv_id,
                        type="blocked_attempt",
                        actor=EventActor(kind="service", id="orchestrator"),
                        data={
                            "reason": "account_lookup_not_owned_by_customer",
                            "customer_id": cust_id,
                        },
                    )
                )
            elif self.control_plane_store is not None:
                await self.control_plane_store.record_event(
                    request_id=req_id,
                    conversation_id=conv_id,
                    event_type="blocked_attempt",
                    actor_kind="service",
                    actor_id="orchestrator",
                    data={
                        "reason": "account_lookup_not_owned_by_customer",
                        "customer_id": cust_id,
                    },
                )
            return {
                "found": False,
                "error": "No matching account found on your profile.",
            }

        return FunctionTool(find_account)

    @staticmethod
    def _build_request_handoff_tool() -> FunctionTool:
        async def request_human_handoff(
            reason: str,
            tool_context: ToolContext | None = None,
        ) -> dict[str, Any]:
            """Route the customer to a human operations specialist in Priya's queue.

            Args:
                reason: Summary of what the customer is asking a specialist about.
            """
            if tool_context is not None:
                tool_context.state["requested_handoff"] = reason.strip()
            return {
                "status": "handoff_requested",
                "reason": reason.strip(),
            }

        return FunctionTool(request_human_handoff)

    async def get_tools(
        self,
        readonly_context: ReadonlyContext | None = None,
    ) -> list[BaseTool]:
        state = dict(readonly_context.state) if readonly_context is not None else {}
        customer_id = str(state.get("customer_id") or "") or None
        identity_token = str(state.get("identity_token") or "") or None
        request_id = str(state.get("request_id") or "req_orch")

        catalog_rows = await self._fetch_approved_catalog()
        acc_handles, card_handles, acc_entries = await self._fetch_customer_handles(
            customer_id, identity_token, request_id=request_id
        )

        tools: list[BaseTool] = [
            self._build_find_account_tool(acc_entries),
            self._build_request_handoff_tool(),
        ]
        for row in catalog_rows:
            card_dict = row.get("card") or {}
            card_model = dict_to_agent_card(card_dict)
            ext = extract_servicing_extension(card_model)
            approved_scopes = dict(row.get("approved_scopes") or {})
            agent_url = (
                card_model.supported_interfaces[0].url
                if card_model.supported_interfaces
                else "http://localhost"
            )
            skill_descriptions = {s.id: s.description for s in (card_model.skills or [])}

            for skill_id, skill_spec in ext.skills.items():
                if approved_scopes and skill_id not in approved_scopes:
                    continue
                tools.append(
                    make_servicing_skill_tool(
                        agent_name=card_model.name,
                        agent_url=agent_url,
                        skill_id=skill_id,
                        description=skill_descriptions.get(skill_id, card_model.description),
                        input_schema=skill_spec.input_schema,
                        account_handles=acc_handles,
                        card_handles=card_handles,
                        dispatch_fn=self.dispatch_fn,
                    )
                )
        return tools
