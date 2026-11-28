"""Framework-free `ServicingAgentExecutor` and A2A v1.0 server factory (`ADR-007`, `ADR-008`)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from a2a.helpers import proto_helpers as ph
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCard, TaskState
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from bank.common.clients import RecordsClient, ServiceClientError
from bank.common.events import AgentInboundWrite
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_SERVICE_KEY,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.keys import (
    MissingKeyMaterialError,
    hash_key_material,
    load_allowed_a2a_caller_hashes,
    load_service_keys,
    require_service_keys_present,
)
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


def coerce_service_result(raw: ServiceResult | dict[str, Any] | None) -> ServiceResult:
    """Validate and coerce raw specialist output into a typed `ServiceResult`."""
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
    """Framework-free A2A v1.0 executor logging inbound calls and emitting `ServiceResult`."""

    def __init__(
        self,
        agent_name: str,
        *,
        handler: SpecialistHandler,
        records_url: str | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
    ) -> None:
        require_service_keys_present(need_service_keys=True)
        self.agent_name = agent_name
        self._handler = handler
        eff_records_url = records_url or os.getenv("FS_RECORDS_URL")
        if records_client is None and not eff_records_url:
            msg = (
                f"ServicingAgentExecutor({agent_name!r}) requires records_client or FS_RECORDS_URL"
            )
            raise ValueError(msg)
        self._records_client: RecordsClient = RecordsClient.coerce(
            records_client,
            base_url=eff_records_url,
            caller_service=agent_name,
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
        raw_data, user_text = _extract_data_and_text(context)
        meta = {
            "identity_token": req_meta.get(META_IDENTITY),
            "approval_token": req_meta.get(META_APPROVAL),
            "request_id": request_id,
            "conversation_id": conversation_id,
            "task_id": task_id,
            "user_text": user_text,
            "raw_metadata": req_meta,
        }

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
            if inspect.iscoroutinefunction(self._handler):
                raw_res = await self._handler(payload, meta)
            else:
                raw_res = await asyncio.to_thread(self._handler, payload, meta)
            result = coerce_service_result(raw_res)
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


class _A2ACallerAuthMiddleware(BaseHTTPMiddleware):
    """Authenticate caller keys on A2A JSON-RPC `POST /` routes per `ADR-007`."""

    def __init__(
        self,
        app: Any,
        *,
        agent_name: str,
        secrets_dir: Path | None = None,
    ) -> None:
        super().__init__(app)
        self._agent_name = agent_name
        self._secrets_dir = secrets_dir
        self._header_name = (
            HEADER_SERVICE_KEY if agent_name == "orchestrator" else HEADER_AGENT_KEY
        )

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.method.upper() != "POST" or request.url.path != "/":
            return await call_next(request)

        provided = (request.headers.get(self._header_name) or "").strip()
        if not provided:
            return JSONResponse(
                status_code=401,
                content={
                    "code": "missing_caller_key",
                    "detail": f"Missing {self._header_name} header",
                },
            )
        try:
            allowed_hashes = load_allowed_a2a_caller_hashes(
                self._agent_name, secrets_dir=self._secrets_dir
            )
        except MissingKeyMaterialError as exc:
            return JSONResponse(
                status_code=503,
                content={"code": "caller_auth_misconfigured", "detail": str(exc)},
            )

        provided_hash = hash_key_material(provided)
        if not any(
            expected and secrets.compare_digest(provided_hash, expected)
            for expected in allowed_hashes.values()
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "code": "invalid_caller_key",
                    "detail": f"Unauthorized A2A caller for {self._agent_name}",
                },
            )
        return await call_next(request)


def create_servicing_app(
    *,
    agent_card: AgentCard,
    executor: AgentExecutor,
    clients: Sequence[Any] | None = None,
    secrets_dir: Path | None = None,
) -> Starlette:
    """Create an authenticated A2A v1.0 Starlette app serving `agent_card` and `executor`."""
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
        handler_aclose = getattr(handler, "aclose", None)
        if callable(handler_aclose):
            await handler_aclose()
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
        *create_jsonrpc_routes(handler, "/", enable_v0_3_compat=False),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(
        _A2ACallerAuthMiddleware,
        agent_name=agent_card.name,
        secrets_dir=secrets_dir,
    )
    app.state.clients = managed_clients
    app.state.executor = executor
    app.state.request_handler = handler
    return app
