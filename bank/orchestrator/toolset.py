"""Dynamic `ServicingToolset(BaseToolset)` and `find_account` (§4.1, `ADR-007`, `ADR-012`)."""

from __future__ import annotations

import inspect
import time
from typing import Any, Literal

import httpx
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.tool_context import ToolContext

from bank.common.clients import (
    ControlPlaneClient,
    CoreClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.events import AuditEventCreate, EventActor
from bank.common.servicing import dict_to_agent_card, extract_servicing_extension

CATALOG_CACHE_TTL_SECONDS = 2.0

FORBIDDEN_TOOL_PARAMS: frozenset[str] = frozenset(
    {"customer_id", "confirmed", "already_funded", "approval_token", "identity_token"}
)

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
        control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        core_client: CoreClient | httpx.AsyncClient | None = None,
        core_url: str | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        records_url: str | None = None,
        cache_ttl_seconds: float = CATALOG_CACHE_TTL_SECONDS,
    ) -> None:
        super().__init__()
        self._use_invocation_cache = False
        self.cp_client = ControlPlaneClient.coerce(
            control_plane_client,
            base_url=control_plane_url,
            caller_service="orchestrator",
        )
        self.core_client = CoreClient.coerce(
            core_client,
            base_url=core_url,
            caller_agent="orchestrator",
        )
        self.records_client = RecordsClient.coerce(
            records_client,
            base_url=records_url,
            caller_service="orchestrator",
        )
        self.cache_ttl_seconds = cache_ttl_seconds
        self._cached_catalog: list[dict[str, Any]] = []
        self._cache_expires_at: float = 0.0

    async def _fetch_approved_catalog(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if now < self._cache_expires_at and self._cached_catalog:
            return self._cached_catalog

        try:
            entries = await self.cp_client.list_approved_catalog()
            rows = [e.model_dump(mode="json") for e in entries]
        except ServiceClientError:
            rows = []

        self._cached_catalog = rows
        self._cache_expires_at = now + self.cache_ttl_seconds
        return rows

    async def fetch_all_catalog(self) -> list[dict[str, Any]]:
        """Return all catalog rows (including `pending` and `suspended`) from Control Plane."""
        try:
            entries = await self.cp_client.list_catalog()
            return [e.model_dump(mode="json") for e in entries]
        except ServiceClientError:
            return []

    async def _fetch_customer_handles(
        self,
        customer_id: str | None,
        identity_token: str | None,
        request_id: str = "req_orch",
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        if not customer_id or not identity_token:
            return [], [], []
        try:
            data = await self.core_client.get_customer_handles(
                customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )
            acc_handles = [str(h) for h in data.account_handles]
            card_handles = [str(h) for h in data.card_handles]
            acc_list = [dict(v) for v in data.accounts_by_handle.values()]
            return acc_handles, card_handles, acc_list
        except ServiceClientError:
            return [], [], []

    def _build_find_account_tool(
        self,
        account_entries: list[dict[str, Any]],
        catalog_rows: list[dict[str, Any]],
    ) -> FunctionTool:
        versions: dict[str, Any] = {
            "agent_cards": {
                str(r["name"]): str(r["card_sha"]) for r in catalog_rows if "name" in r
            },
            "image_digests": {
                str(r["name"]): str(r["image_digest"]) for r in catalog_rows if "name" in r
            },
        }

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
            try:
                await self.records_client.append_event(
                    AuditEventCreate(
                        request_id=req_id,
                        conversation_id=conv_id,
                        type="blocked_attempt",
                        actor=EventActor(kind="service", id="orchestrator"),
                        data={
                            "reason": "account_lookup_not_owned_by_customer",
                            "customer_id": cust_id,
                        },
                        versions=versions,
                    )
                )
            except ServiceClientError:
                pass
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
            self._build_find_account_tool(acc_entries, catalog_rows),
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
                    )
                )
        return tools
