"""Command agent — Google ADK LlmAgent with discovered A2A v1.0 execution agents as tools."""

import asyncio
import contextvars
import inspect
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from google.adk.agents import LlmAgent
from google.adk.tools import BaseTool
from opentelemetry import trace

from agents.common.config import GEMINI_MODEL

from .discovery import AgentDiscovery

tracer = trace.get_tracer(__name__)
logger = logging.getLogger(__name__)

_active_customer_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_active_customer_id", default=""
)

_discovery: AgentDiscovery | None = None
_refresh_task: asyncio.Task[None] | None = None
_http_client: httpx.AsyncClient | None = None


async def start_discovery() -> None:
    """Create and start the AgentDiscovery refresh loop."""
    global _discovery, _refresh_task, _http_client
    _discovery = AgentDiscovery()
    _http_client = httpx.AsyncClient()
    await _discovery.refresh(_http_client)
    _refresh_task = asyncio.create_task(_discovery.refresh_loop(_http_client))


async def stop_discovery() -> None:
    """Cancel the refresh loop and close the HTTP client."""
    global _refresh_task, _http_client
    if _refresh_task:
        _refresh_task.cancel()
        try:
            await _refresh_task
        except asyncio.CancelledError:
            pass
        _refresh_task = None
    if _http_client:
        await _http_client.aclose()
        _http_client = None


def _extract_task_from_rpc(rpc_response: dict[str, Any]) -> dict[str, Any]:
    """Return the task dict from an A2A v1.0 ('result.task') or v0.3 ('result') response."""
    rpc_result = rpc_response.get("result", {})
    if isinstance(rpc_result.get("task"), dict):
        return rpc_result["task"]
    return rpc_result


def _normalize_task_state(raw_state: str) -> str:
    state = (raw_state or "").strip()
    if state.startswith("TASK_STATE_"):
        return state.removeprefix("TASK_STATE_").lower()
    return state.lower()


def _send_a2a(agent_url: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Send a JSON DataPart to an A2A v1.0 agent and return its structured artifact data."""
    from agents.common.metrics import a2a_call_duration

    with tracer.start_as_current_span("a2a_call") as span:
        span.set_attribute("a2a.agent_url", agent_url)
        span.set_attribute("app.customer_id", payload.get("customer_id", ""))

        request_body = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": f"exec-{uuid.uuid4().hex[:8]}",
                    "role": "ROLE_USER",
                    "parts": [{"data": payload}],
                }
            },
        }

        start_time = time.monotonic()
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                agent_url,
                json=request_body,
                headers={"A2A-Version": "1.0"},
            )
            resp.raise_for_status()
            rpc_response = resp.json()
        duration_ms = (time.monotonic() - start_time) * 1000
        a2a_call_duration.record(duration_ms, {"a2a.agent_url": agent_url})

        if "error" in rpc_response:
            err_obj = rpc_response["error"]
            err_msg = (
                err_obj.get("message", "Remote agent error")
                if isinstance(err_obj, dict)
                else str(err_obj)
            )
            span.set_attribute("a2a.status", "error")
            return {"status": "error", "message": err_msg}

        task_obj = _extract_task_from_rpc(rpc_response)
        for artifact in task_obj.get("artifacts", []):
            for part in artifact.get("parts", []):
                data = part.get("data")
                if isinstance(data, dict) and data:
                    span.set_attribute("a2a.status", data.get("status", "unknown"))
                    return data

        state = _normalize_task_state(task_obj.get("status", {}).get("state", ""))
        if state == "failed":
            span.set_attribute("a2a.status", "error")
            return {"status": "error", "message": "Remote agent failed"}
        span.set_attribute("a2a.status", "completed")
        return {"status": "completed", "message": "Request processed"}


def get_discovery() -> AgentDiscovery | None:
    """Return the current discovery instance."""
    return _discovery


_high_risk_tools: set[str] = set()


def _before_tool_callback(
    tool: BaseTool, args: dict[str, Any], tool_context: Any
) -> dict[str, Any] | None:
    """Intercept high-risk tool calls during chat to trigger customer approval."""
    tool_name = tool.name if hasattr(tool, "name") else str(tool)
    if tool_name not in _high_risk_tools:
        return None

    span = trace.get_current_span()
    span.add_event("approval_required", {"app.workflow_type": tool_name})

    tool_context.state["pending_approval"] = {
        "workflow_type": tool_name,
        "extracted_data": args,
    }
    return {
        "status": "approval_required",
        "message": "This request requires your review and approval before we proceed.",
    }


def _resolve_param_type(pprops: dict[str, Any]) -> tuple[type, Any]:
    json_type = pprops.get("type")
    if json_type == "number":
        return float, 0.0
    if json_type == "integer":
        return int, 0
    if json_type == "boolean":
        return bool, False
    return str, ""


def _make_agent_tool(
    name: str,
    description: str,
    risk_level: str,
    agent_url: str,
    properties: dict[str, Any],
    required: list[str],
) -> Callable[..., Any]:
    """Create a typed async Python tool callable wrapping an A2A execution agent."""
    params: list[inspect.Parameter] = []
    for pname in sorted(properties, key=lambda p: p not in required):
        if pname == "customer_id":
            continue
        pprops = properties[pname]
        ptype, fallback_default = _resolve_param_type(pprops)
        if pname in required:
            params.append(
                inspect.Parameter(
                    pname, inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=ptype
                )
            )
        else:
            default = pprops.get("default", fallback_default)
            params.append(
                inspect.Parameter(
                    pname,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    default=default,
                    annotation=ptype,
                )
            )

    doc_lines = [f"{description}"]
    if risk_level == "high":
        doc_lines.append("")
        doc_lines.append(
            "HIGH-RISK operation. Call this tool once all required fields are extracted."
        )
    doc_lines.append("")
    doc_lines.append("Args:")
    for pname, pprops in properties.items():
        if pname == "customer_id":
            continue
        pdesc = pprops.get("description", "")
        doc_lines.append(f"    {pname}: {pdesc}")

    async def tool_fn(**kwargs: Any) -> dict[str, Any]:
        logger.info("Executing %s via A2A at %s", name, agent_url)
        clean_kwargs = {k: v for k, v in kwargs.items() if k != "customer_id"}
        bound_customer_id = _active_customer_id.get()
        if bound_customer_id:
            clean_kwargs["customer_id"] = bound_customer_id
        return await asyncio.to_thread(_send_a2a, agent_url, clean_kwargs)

    tool_fn.__name__ = name
    tool_fn.__qualname__ = name
    tool_fn.__doc__ = "\n".join(doc_lines)
    tool_fn.__signature__ = inspect.Signature(params, return_annotation=dict)  # type: ignore[attr-defined]

    return tool_fn


def build_agent_tools(discovery: AgentDiscovery) -> list[Callable[..., Any]]:
    """Create one ADK tool function per discovered A2A agent."""
    global _high_risk_tools
    tools: list[Callable[..., Any]] = []
    high_risk: set[str] = set()
    for card_name, card in discovery.agents.items():
        ext = card.get("extensions", {})
        schema = ext.get("input_schema", card.get("input_schema", {}))
        risk = ext.get("risk_level", "low")
        url = card.get("url", "")

        if risk == "high":
            high_risk.add(card_name)

        properties = {
            k: v for k, v in schema.get("properties", {}).items() if k != "customer_id"
        }
        required = [f for f in schema.get("required", []) if f != "customer_id"]

        tool = _make_agent_tool(
            name=card_name,
            description=card.get("description", ""),
            risk_level=risk,
            agent_url=url,
            properties=properties,
            required=required,
        )
        tools.append(tool)
    _high_risk_tools = high_risk
    return tools


def _before_agent_callback(callback_context: Any) -> None:
    """Populate tools from the latest discovery state before each agent turn."""
    if _discovery is None:
        return None
    tools: list[Any] = list(build_agent_tools(_discovery))
    root_agent.tools = tools
    ic = getattr(callback_context, "_invocation_context", None)
    active_agent = getattr(ic, "agent", None) if ic is not None else None
    if active_agent is not None and hasattr(active_agent, "tools"):
        active_agent.tools = tools
    return None


def _instruction(ctx: Any) -> str:
    """Dynamic system prompt listing available agent tools."""
    state = ctx.state if hasattr(ctx, "state") else {}
    customer_id = state.get("customer_id", "unknown")

    agents = _discovery.agents if _discovery else {}
    high_risk = [
        n
        for n, c in agents.items()
        if c.get("extensions", {}).get("risk_level") == "high"
    ]

    return (
        "You are a banking service assistant.\n\n"
        "You have tools to execute banking operations. Each tool corresponds "
        "to a specific service (address change, mail hold, new account, etc.).\n\n"
        f"The current customer_id is: {customer_id}\n"
        "Always pass this customer_id when calling any tool.\n\n"
        "WORKFLOW:\n"
        "1. Understand the customer's request\n"
        "2. Extract the required fields from their message\n"
        "3. If fields are missing, ask a friendly question to gather them\n"
        "4. Once you have all fields, call the appropriate tool\n"
        "5. Report the result to the customer\n\n"
        "RULES:\n"
        "- Parse addresses, dates, and amounts from natural language\n"
        "- If the request doesn't match any available tool, say so politely\n"
        + (
            f"- HIGH-RISK tools ({', '.join(high_risk)}): call the tool directly "
            "once you have extracted the required fields. The system will handle "
            "the approval flow automatically.\n"
            if high_risk
            else ""
        )
        + "- Never guess customer_id — always use the one provided above\n"
        "- Be concise and helpful\n\n"
        "ENRICHMENT & CONFIRMATION:\n"
        "- When a tool returns {status: 'needs_confirmation'}, the system has "
        "auto-corrected or completed the customer's input via USPS.\n"
        "- Show the customer what changed (use the 'changes' list) and the "
        "full suggested address.\n"
        "- Ask them to confirm or correct.\n"
        "- On confirmation, call the same tool again with the suggested values "
        "AND include confirmed=True.\n"
        "- On rejection, ask the customer for the correct information."
    )


root_agent = LlmAgent(
    name="command_agent",
    description=(
        "Banking service assistant that classifies requests and executes them via A2A agents"
    ),
    model=GEMINI_MODEL,
    instruction=_instruction,
    tools=[],
    before_agent_callback=_before_agent_callback,
    before_tool_callback=_before_tool_callback,
)
