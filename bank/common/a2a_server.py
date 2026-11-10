"""`ServicingAgentExecutor` and A2A v1.0 specialist server factory (Build Plan §2.4, Pass E1)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

import httpx
from a2a.helpers import proto_helpers as ph
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCard, TaskState
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import BaseNode
from google.genai import types as genai_types
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from bank.common.clients import RecordsClient, ServiceClientError
from bank.common.events import AgentInboundWrite
from bank.common.ids import (
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.keys import (
    MissingKeyMaterialError,
    load_service_keys,
    require_service_keys_present,
)
from bank.common.llm import litellm_call_context
from bank.common.servicing import ServiceResult, ServicingPayload

logger = logging.getLogger(__name__)

SpecialistHandler = Callable[
    [ServicingPayload, dict[str, Any]],
    ServiceResult | dict[str, Any] | Awaitable[ServiceResult | dict[str, Any]],
]


def _extract_data_and_text(context: RequestContext) -> tuple[dict[str, Any] | None, str]:
    data_payload: dict[str, Any] | None = None
    texts: list[str] = []
    msg = getattr(context, "message", None)
    if msg is not None and getattr(msg, "parts", None):
        for item in ph.get_data_parts(msg.parts):
            if isinstance(item, dict):
                data_payload = dict(item)
                break
        for text in ph.get_text_parts(msg.parts):
            if text:
                texts.append(text)
    return data_payload, "\n".join(texts).strip()


def _coerce_service_result(raw: ServiceResult | dict[str, Any] | None) -> ServiceResult:
    if isinstance(raw, ServiceResult):
        return raw
    if isinstance(raw, dict):
        try:
            return ServiceResult.model_validate(raw)
        except ValidationError as exc:
            return ServiceResult(
                status="refused",
                code="invalid_specialist_output",
                errors=[str(exc)],
            )
    return ServiceResult(
        status="refused",
        code="empty_specialist_output",
        errors=["Specialist returned no structured ServiceResult"],
    )


class ServicingAgentExecutor(AgentExecutor):
    """Unified A2A executor for Python, ADK `LlmAgent`, and ADK `Workflow` specialists."""

    def __init__(
        self,
        agent_name: str,
        *,
        handler: SpecialistHandler | None = None,
        adk_node: BaseNode | None = None,
        records_url: str | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
    ) -> None:
        if handler is None and adk_node is None:
            msg = "ServicingAgentExecutor requires either `handler` or `adk_node`"
            raise ValueError(msg)
        require_service_keys_present(need_service_keys=True)
        self.agent_name = agent_name
        self._handler = handler
        self._adk_node = adk_node
        eff_records_url = records_url or os.getenv("FS_RECORDS_URL")
        if records_client is None and not eff_records_url:
            msg = (
                f"ServicingAgentExecutor({agent_name!r}) requires "
                "records_client or FS_RECORDS_URL"
            )
            raise ValueError(msg)
        self._records_client: RecordsClient = RecordsClient.coerce(
            records_client,
            base_url=eff_records_url,
            caller_service=agent_name,
        )
        self._session_service = InMemorySessionService()
        self._runner: Runner | None = None
        if adk_node is not None:
            self._runner = Runner(
                app_name=agent_name,
                node=adk_node,
                session_service=self._session_service,
                auto_create_session=True,
            )

    async def _log_inbound_call(
        self,
        *,
        request_id: str,
        conversation_id: str,
        task_id: str,
        payload: ServicingPayload,
        status: str,
    ) -> None:
        svc_keys = load_service_keys()
        if self.agent_name not in svc_keys:
            msg = (
                f"Service key for {self.agent_name!r} is missing from service_keys.yaml. "
                "Run `python scripts/gen_keys.py`."
            )
            raise MissingKeyMaterialError(msg)
        await self._records_client.log_agent_inbound(
            AgentInboundWrite(
                request_id=request_id,
                conversation_id=conversation_id,
                agent=self.agent_name,
                task_id=task_id,
                mode=payload.mode,
                skill=payload.skill,
                status=status,
            ),
            caller_service=self.agent_name,
        )

    async def _run_adk_node(
        self,
        *,
        task_id: str,
        payload: ServicingPayload,
        meta: dict[str, Any],
        user_text: str,
    ) -> ServiceResult:
        if self._runner is None:
            return ServiceResult(
                status="refused",
                code="runner_not_configured",
                errors=["ADK Runner is not configured"],
            )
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
        new_message: genai_types.Content | None = None
        node_model = getattr(self._adk_node, "model", None)
        if node_model is not None:
            prompt_text = f"mode={payload.mode} skill={payload.skill} values={merged_values}"
            new_message = genai_types.Content(
                role="user",
                parts=[genai_types.Part.from_text(text=prompt_text)],
            )
        elif user_text:
            new_message = genai_types.Content(
                role="user",
                parts=[genai_types.Part.from_text(text=user_text)],
            )

        last_output: dict[str, Any] | None = None
        last_text_parts: list[str] = []
        with litellm_call_context(
            agent_name=self.agent_name,
            request_id=req_id_str,
            conversation_id=session_id,
        ):
            async for event in self._runner.run_async(
                user_id=str(meta.get("customer_id") or "specialist"),
                session_id=session_id,
                new_message=new_message,
                state_delta=state_delta,
            ):
                ev_output = getattr(event, "output", None)
                if isinstance(ev_output, dict):
                    last_output = ev_output
                if event.content and event.content.parts:
                    for p in event.content.parts:
                        if p.text:
                            last_text_parts.append(p.text)

        session = await self._session_service.get_session(
            app_name=self.agent_name,
            user_id=str(meta.get("customer_id") or "specialist"),
            session_id=session_id,
        )
        if session and isinstance(session.state.get("service_result"), dict):
            return _coerce_service_result(session.state["service_result"])
        if last_output is not None:
            return _coerce_service_result(last_output)
        if last_text_parts:
            question = "\n".join(last_text_parts).strip()
            return ServiceResult(status="input_required", question=question)
        return ServiceResult(
            status="refused",
            code="no_workflow_result",
            errors=["ADK execution completed without producing a ServiceResult"],
        )

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or "task-default"
        context_id = context.context_id or "ctx-default"
        if getattr(context, "current_task", None) is None:
            msg = getattr(context, "message", None)
            await event_queue.enqueue_event(
                ph.new_task(
                    task_id,
                    context_id,
                    TaskState.TASK_STATE_SUBMITTED,
                    history=[msg] if msg is not None else [],
                )
            )
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.start_work()

        req_meta = dict(context.metadata or {})
        request_id = str(req_meta.get(META_REQUEST_ID) or "req_unknown")
        conversation_id = str(req_meta.get(META_CONVERSATION_ID) or context_id)
        meta = {
            "identity_token": req_meta.get(META_IDENTITY),
            "approval_token": req_meta.get(META_APPROVAL),
            "request_id": request_id,
            "conversation_id": conversation_id,
            "task_id": task_id,
            "raw_metadata": req_meta,
        }

        raw_data, user_text = _extract_data_and_text(context)
        try:
            if raw_data is not None:
                payload = ServicingPayload.model_validate(raw_data)
            else:
                payload = ServicingPayload(
                    mode="prepare",
                    skill=self.agent_name,
                    values={"user_text": user_text} if user_text else {},
                )
        except ValidationError as exc:
            refused = ServiceResult(
                status="refused",
                code="invalid_request_payload",
                errors=[str(exc)],
            )
            await self._emit_result(updater, refused)
            return

        try:
            if self._handler is not None:
                if inspect.iscoroutinefunction(self._handler):
                    raw_res = await self._handler(payload, meta)
                else:
                    raw_res = await asyncio.to_thread(self._handler, payload, meta)
                result = _coerce_service_result(raw_res)
            else:
                result = await self._run_adk_node(
                    task_id=task_id,
                    payload=payload,
                    meta=meta,
                    user_text=user_text,
                )
        except Exception as exc:
            logger.exception("Unhandled error in specialist %s", self.agent_name)
            result = ServiceResult(
                status="refused",
                code="specialist_exception",
                errors=[str(exc)],
            )

        try:
            await self._log_inbound_call(
                request_id=request_id,
                conversation_id=conversation_id,
                task_id=task_id,
                payload=payload,
                status=result.status,
            )
        except ServiceClientError as exc:
            logger.error("Failed to log inbound call for %s: %s", self.agent_name, exc)
            await updater.failed(
                message=updater.new_agent_message(
                    [ph.new_text_part(f"Audit log failure: {exc.message}")]
                )
            )
            return
        await self._emit_result(updater, result)

    @staticmethod
    async def _emit_result(updater: TaskUpdater, result: ServiceResult) -> None:
        result_dict = result.model_dump(mode="json", exclude_none=True)
        await updater.add_artifact(
            [ph.new_data_part(result_dict)],
            name="service_result",
            last_chunk=True,
        )
        if result.status == "input_required":
            msg = updater.new_agent_message(
                [ph.new_text_part(result.question or "Additional input required.")]
            )
            await updater.requires_input(message=msg)
            return

        summary = result.question or (result.errors[0] if result.errors else None) or result.status
        msg = updater.new_agent_message([ph.new_text_part(summary)])
        await updater.complete(message=msg)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(
            event_queue,
            context.task_id or "task-default",
            context.context_id or "ctx-default",
        )
        await updater.cancel()


def create_servicing_app(
    *,
    agent_card: AgentCard,
    executor: ServicingAgentExecutor,
    clients: Sequence[Any] | None = None,
) -> Starlette:
    """Create an A2A v1.0 Starlette app serving `agent_card` and `executor`."""
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )

    managed_clients: list[Any] = [c for c in (clients or []) if c is not None]
    rec_client = getattr(executor, "_records_client", None)
    if rec_client is not None and rec_client not in managed_clients:
        managed_clients.append(rec_client)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        yield
        for client in managed_clients:
            aclose = getattr(client, "aclose", None)
            if callable(aclose):
                await aclose()

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "healthy", "agent": agent_card.name})

    routes = [
        Route("/health", health, methods=["GET"]),
        *create_agent_card_routes(agent_card),
        *create_agent_card_routes(agent_card, card_url="/.well-known/agent.json"),
        *create_jsonrpc_routes(handler, "/", enable_v0_3_compat=True),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.clients = managed_clients
    return app
