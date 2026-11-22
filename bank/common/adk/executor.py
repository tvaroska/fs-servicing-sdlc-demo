"""Google ADK `Runner` adapter for `ServicingAgentExecutor` (`ADR-008`)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import BaseNode
from google.genai import types as genai_types

from bank.common.a2a_server import (
    ServicingAgentExecutor,
    SpecialistHandler,
    coerce_service_result,
)
from bank.common.adk.guardrails import PAUSED_PREFIX
from bank.common.adk.llm import litellm_call_context
from bank.common.clients import RecordsClient
from bank.common.servicing import ServiceResult, ServicingPayload


def _build_adk_user_message(
    *,
    adk_node: BaseNode,
    payload: ServicingPayload,
    merged_values: dict[str, Any],
    user_text: str,
) -> genai_types.Content | None:
    if getattr(adk_node, "model", None) is not None:
        prompt_text = f"mode={payload.mode} skill={payload.skill} values={merged_values}"
        return genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=prompt_text)],
        )
    if user_text:
        return genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=user_text)],
        )
    return None


def build_adk_node_handler(
    agent_name: str,
    adk_node: BaseNode,
    *,
    plugins: Sequence[BasePlugin] | None = None,
    session_service: InMemorySessionService | None = None,
) -> tuple[SpecialistHandler, InMemorySessionService]:
    """Bind an ADK `BaseNode` (`LlmAgent` or `Workflow`) as a `SpecialistHandler`."""
    active_sessions = session_service or InMemorySessionService()
    runner = Runner(
        app_name=agent_name,
        node=adk_node,
        session_service=active_sessions,
        plugins=list(plugins) if plugins else None,
        auto_create_session=True,
    )

    async def _handler(payload: ServicingPayload, meta: dict[str, Any]) -> ServiceResult:
        user_text = str(meta.get("user_text") or "")
        task_id = str(meta.get("task_id") or "task-default")
        merged_values = dict(payload.values)
        if user_text and "user_text" not in merged_values:
            merged_values["user_text"] = user_text
        state_delta: dict[str, Any] = {
            "mode": payload.mode,
            "skill": payload.skill,
            "values": merged_values,
            "meta": dict(meta),
            **merged_values,
        }
        session_id = str(meta.get("conversation_id") or task_id)
        req_id_str = str(meta.get("request_id") or "req_unknown")
        user_id = str(meta.get("customer_id") or "specialist")
        new_message = _build_adk_user_message(
            adk_node=adk_node,
            payload=payload,
            merged_values=merged_values,
            user_text=user_text,
        )

        last_output: dict[str, Any] | None = None
        last_text_parts: list[str] = []
        with litellm_call_context(
            agent_name=agent_name,
            request_id=req_id_str,
            conversation_id=session_id,
        ):
            async for event in runner.run_async(
                user_id=user_id,
                session_id=session_id,
                new_message=new_message,
                state_delta=state_delta,
            ):
                ev_output = getattr(event, "output", None)
                if isinstance(ev_output, dict):
                    last_output = ev_output
                if event.content and event.content.parts:
                    last_text_parts.extend(p.text for p in event.content.parts if p.text)

        session = await active_sessions.get_session(
            app_name=agent_name,
            user_id=user_id,
            session_id=session_id,
        )
        if session and isinstance(session.state.get("service_result"), dict):
            return coerce_service_result(session.state["service_result"])
        if last_output is not None:
            return coerce_service_result(last_output)
        if last_text_parts:
            raw_text = "\n".join(last_text_parts).strip()
            question = (
                raw_text.removeprefix(PAUSED_PREFIX).strip()
                if raw_text.startswith(PAUSED_PREFIX)
                else raw_text
            )
            return ServiceResult(status="input_required", question=question)
        return ServiceResult(
            status="refused",
            code="no_workflow_result",
            errors=["ADK execution completed without producing a ServiceResult"],
        )

    return _handler, active_sessions


class AdkServicingAgentExecutor(ServicingAgentExecutor):
    """`ServicingAgentExecutor` wired to a Google ADK `LlmAgent` or `Workflow` node."""

    def __init__(
        self,
        agent_name: str,
        *,
        adk_node: BaseNode,
        plugins: Sequence[BasePlugin] | None = None,
        records_url: str | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
    ) -> None:
        handler, session_service = build_adk_node_handler(
            agent_name,
            adk_node,
            plugins=plugins,
        )
        self._adk_node = adk_node
        self._session_service = session_service
        super().__init__(
            agent_name,
            handler=handler,
            records_url=records_url,
            records_client=records_client,
        )
