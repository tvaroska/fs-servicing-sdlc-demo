"""Dynamic `ServicingToolset(BaseToolset)` and `find_account` (§4.1, `ADR-007`, `ADR-012`)."""

from __future__ import annotations

import inspect
import re
import time
from typing import Any, Literal

import httpx
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.tool_context import ToolContext

from bank.common.clients import ControlPlaneClient, CoreClient, RecordsClient
from bank.common.clients.control_plane import CatalogEntryModel
from bank.common.events import AuditEventCreate, BlockedAttemptEventData, EventActor
from bank.common.servicing import dict_to_agent_card, extract_servicing_extension
from bank.orchestrator.models import (
    AccountHandleEntry,
    AccountLookupResponse,
    CustomerHandlesBundle,
    HandoffToolResponse,
    QueuedSkillResponse,
)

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


def _build_skill_parameter(
    prop_name: str,
    prop_spec: dict[str, Any],
    *,
    is_required: bool,
    account_handles: list[str],
    card_handles: list[str],
) -> tuple[inspect.Parameter, Any, str]:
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

    default_val = inspect.Parameter.empty if is_required else None
    final_annotation = py_type if is_required else (py_type | None)
    param = inspect.Parameter(
        prop_name,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        default=default_val,
        annotation=final_annotation,
    )
    prop_desc = str(prop_spec.get("description") or prop_name)
    return param, final_annotation, f"    {prop_name}: {prop_desc}"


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
    annotations: dict[str, Any] = {"return": QueuedSkillResponse}
    doc_lines: list[str] = [description, "", "Args:"]

    sorted_props = sorted(
        properties.items(),
        key=lambda kv: (0 if kv[0] in required_set else 1, kv[0]),
    )
    for prop_name, prop_spec in sorted_props:
        if prop_name in FORBIDDEN_TOOL_PARAMS or prop_spec.get("x-internal"):
            continue
        param, final_ann, doc_line = _build_skill_parameter(
            prop_name,
            prop_spec,
            is_required=prop_name in required_set,
            account_handles=account_handles,
            card_handles=card_handles,
        )
        params.append(param)
        annotations[prop_name] = final_ann
        doc_lines.append(doc_line)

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
    ) -> QueuedSkillResponse:
        clean_args = {
            k: v for k, v in kwargs.items() if v is not None and k not in FORBIDDEN_TOOL_PARAMS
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
            if hasattr(tool_context, "actions"):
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
        return_annotation=QueuedSkillResponse,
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
        self._cached_catalog: list[CatalogEntryModel] = []
        self._cache_expires_at: float = 0.0

    async def _fetch_approved_catalog(self) -> list[CatalogEntryModel]:
        now = time.monotonic()
        if now < self._cache_expires_at and self._cached_catalog:
            return self._cached_catalog
        entries = await self.cp_client.list_approved_catalog()
        self._cached_catalog = entries
        self._cache_expires_at = now + self.cache_ttl_seconds
        return entries

    async def fetch_all_catalog(self) -> list[CatalogEntryModel]:
        """Return all catalog rows (including `pending` and `suspended`) from Control Plane."""
        return await self.cp_client.list_catalog()

    async def _fetch_customer_handles(
        self,
        customer_id: str | None,
        identity_token: str | None,
        request_id: str = "req_orch",
    ) -> CustomerHandlesBundle:
        if not customer_id or not identity_token:
            return CustomerHandlesBundle()
        data = await self.core_client.get_customer_handles(
            customer_id,
            identity_token=identity_token,
            request_id=request_id,
        )
        acc_entries: list[AccountHandleEntry] = [
            {
                "account_id": str(v.get("account_id") or ""),
                "handle": str(v.get("handle") or ""),
                "type": str(v.get("type") or ""),
                "last4": str(v.get("last4") or ""),
                "status": str(v.get("status") or ""),
            }
            for v in data.accounts_by_handle.values()
        ]
        return CustomerHandlesBundle(
            account_handles=[str(h) for h in data.account_handles],
            card_handles=[str(h) for h in data.card_handles],
            account_entries=acc_entries,
        )

    def _build_find_account_tool(
        self,
        account_entries: list[AccountHandleEntry],
        catalog_rows: list[CatalogEntryModel],
    ) -> FunctionTool:
        versions: dict[str, Any] = {
            "agent_cards": {r.name: r.card_sha for r in catalog_rows},
            "image_digests": {r.name: r.image_digest for r in catalog_rows},
        }

        async def find_account(
            description: str,
            tool_context: ToolContext | None = None,
        ) -> AccountLookupResponse:
            """Resolve a natural-language account description against customer accounts.

            Args:
                description: Account description (e.g. 'checking' or 'savings ending 1002').
            """
            needle = description.strip().lower()
            for entry in account_entries:
                handle = str(entry.get("handle") or "")
                if needle == handle.lower():
                    return {
                        "found": True,
                        "handle": handle,
                        "type": str(entry.get("type") or ""),
                    }

            explicit_digits = set(re.findall(r"\d{3,}", needle))
            if explicit_digits:
                digit_matches = [
                    entry
                    for entry in account_entries
                    if str(entry.get("last4") or "").lower() in explicit_digits
                ]
                if len(digit_matches) == 1:
                    matched = digit_matches[0]
                    return {
                        "found": True,
                        "handle": str(matched.get("handle") or ""),
                        "type": str(matched.get("type") or ""),
                    }
            else:
                type_matches = [
                    entry
                    for entry in account_entries
                    if entry.get("type") and str(entry["type"]).lower() in needle
                ]
                if len(type_matches) == 1:
                    matched = type_matches[0]
                    return {
                        "found": True,
                        "handle": str(matched.get("handle") or ""),
                        "type": str(matched.get("type") or ""),
                    }
                if len(type_matches) > 1:
                    return {
                        "found": False,
                        "error": (
                            "Multiple matching accounts found on your profile; "
                            "please include the last 4 digits."
                        ),
                    }

            st: Any = tool_context.state if tool_context is not None else {}
            req_id = str(st.get("request_id") or "req_orch")
            conv_id = str(st.get("conversation_id") or "conv_orch")
            cust_id = str(st.get("customer_id") or "unknown")
            await self.records_client.append_event(
                AuditEventCreate(
                    request_id=req_id,
                    conversation_id=conv_id,
                    type="blocked_attempt",
                    actor=EventActor(kind="service", id="orchestrator"),
                    data=BlockedAttemptEventData(
                        reason="account_lookup_not_owned_by_customer",
                        customer_id=cust_id,
                    ).model_dump(mode="json", exclude_none=True),
                    versions=versions,
                )
            )
            return {"found": False, "error": "No matching account found on your profile."}

        return FunctionTool(find_account)

    @staticmethod
    def _build_request_handoff_tool() -> FunctionTool:
        async def request_human_handoff(
            reason: str,
            tool_context: ToolContext | None = None,
        ) -> HandoffToolResponse:
            """Route the customer to a human operations specialist in Priya's queue.

            Args:
                reason: Summary of what the customer is asking a specialist about.
            """
            if tool_context is not None:
                tool_context.state["requested_handoff"] = reason.strip()
            return {"status": "handoff_requested", "reason": reason.strip()}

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
        bundle = await self._fetch_customer_handles(
            customer_id, identity_token, request_id=request_id
        )

        tools: list[BaseTool] = [
            self._build_find_account_tool(bundle.account_entries, catalog_rows),
            self._build_request_handoff_tool(),
        ]
        for row in catalog_rows:
            card_model = dict_to_agent_card(row.card)
            ext = extract_servicing_extension(card_model)
            agent_url = (
                card_model.supported_interfaces[0].url
                if card_model.supported_interfaces
                else "http://localhost"
            )
            skill_descriptions = {s.id: s.description for s in (card_model.skills or [])}

            for skill_id, skill_spec in ext.skills.items():
                if row.approved_scopes and skill_id not in row.approved_scopes:
                    continue
                tools.append(
                    make_servicing_skill_tool(
                        agent_name=card_model.name,
                        agent_url=agent_url,
                        skill_id=skill_id,
                        description=skill_descriptions.get(skill_id, card_model.description),
                        input_schema=skill_spec.input_schema,
                        account_handles=bundle.account_handles,
                        card_handles=bundle.card_handles,
                    )
                )
        return tools
