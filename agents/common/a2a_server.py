"""Shared A2A v1.0 server helpers built on a2a-sdk 1.1+ Starlette routes."""

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import httpx
from a2a.helpers import proto_helpers as ph
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    TaskState,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, TransportProtocol
from opentelemetry import trace
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agents.common.config import REGISTRY_URL

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

RPC_PATH = "/"
LEGACY_CARD_PATH = "/.well-known/agent.json"


def build_a2a_agent_card(
    *,
    name: str,
    url: str,
    version: str,
    description: str,
    display_name: str,
    risk_level: str,
    input_schema: dict,
    skills: list[dict] | None = None,
) -> dict:
    """Construct the registry agent card dict carrying UI/routing extensions."""
    return {
        "name": name,
        "url": url,
        "version": version,
        "description": description,
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": skills or [{"id": name, "name": display_name, "description": description}],
        "extensions": {
            "display_name": display_name,
            "risk_level": risk_level,
            "input_schema": input_schema,
        },
    }


def build_sdk_agent_card(
    *,
    name: str,
    url: str,
    version: str,
    description: str,
    display_name: str,
    risk_level: str,
    input_schema: dict | None = None,
) -> AgentCard:
    """Build an a2a-sdk 1.1+ protobuf AgentCard advertising A2A v1.0 JSON-RPC."""
    del input_schema
    return AgentCard(
        name=name,
        description=description,
        version=version,
        supported_interfaces=[
            AgentInterface(
                url=url,
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version=PROTOCOL_VERSION_1_0,
            )
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["application/json"],
        skills=[
            AgentSkill(
                id=name,
                name=display_name,
                description=description,
                tags=[risk_level],
            )
        ],
    )


_build_a2a_agent_card = build_sdk_agent_card


def extract_a2a_payload(context: RequestContext) -> dict[str, Any]:
    """Extract a JSON dict payload from an inbound A2A v1.0 or unit-test message."""
    msg = getattr(context, "message", None)
    if msg is not None and getattr(msg, "parts", None):
        data_parts = ph.get_data_parts(msg.parts)
        for item in data_parts:
            if isinstance(item, dict):
                return item
        for text in ph.get_text_parts(msg.parts):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

    params = getattr(context, "_params", None)
    if params and getattr(params, "message", None):
        for part in params.message.parts:
            root = getattr(part, "root", part)
            if hasattr(root, "data") and isinstance(root.data, dict):
                return root.data
            if hasattr(root, "text") and isinstance(root.text, str):
                try:
                    parsed = json.loads(root.text)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    return {}


class SimpleAgentExecutor(AgentExecutor):
    """Wraps an execute(data) -> dict callable into an A2A v1.0 AgentExecutor."""

    def __init__(self, execute_fn: Callable[[dict], Any], agent_name: str = ""):
        self._execute_fn = execute_fn
        self._agent_name = agent_name

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        with tracer.start_as_current_span("agent_execute") as span:
            task_id = context.task_id or ""
            context_id = context.context_id or ""
            span.set_attribute("a2a.task_id", task_id)
            span.set_attribute("a2a.context_id", context_id)

            payload = extract_a2a_payload(context)
            span.set_attribute("app.customer_id", payload.get("customer_id", ""))

            if inspect.iscoroutinefunction(self._execute_fn):
                result = await self._execute_fn(payload)
            else:
                result = await asyncio.to_thread(self._execute_fn, payload)

            span.set_attribute("app.result_status", result.get("status", "unknown"))

            from agents.common.metrics import error_counter, request_counter

            request_counter.add(1, {"workflow_type": self._agent_name})
            if result.get("status") != "completed":
                error_counter.add(1, {"workflow_type": self._agent_name})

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
            await updater.add_artifact(
                [ph.new_data_part(result)],
                artifact_id=f"{task_id}-result" if task_id else None,
                name="result",
                last_chunk=True,
            )

            result_status = result.get("status", "")
            if result_status == "completed":
                await updater.complete()
            elif result_status == "needs_confirmation":
                await updater.requires_input()
            else:
                await updater.failed()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        await updater.cancel()


def _make_lifespan(
    *,
    agent_name: str,
    register_with_registry: bool,
    heartbeat_interval: int,
    registry_card: dict | None,
    extra_lifespan: Callable[[Starlette], AbstractAsyncContextManager[None]] | None = None,
):
    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        http_client: httpx.AsyncClient | None = None
        heartbeat_task: asyncio.Task | None = None

        if register_with_registry and registry_card is not None:
            http_client = httpx.AsyncClient()
            app.state.http_client = http_client
            try:
                resp = await http_client.post(f"{REGISTRY_URL}/agents/register", json=registry_card)
                resp.raise_for_status()
                logger.info("Registered %s with registry at %s", agent_name, REGISTRY_URL)
            except httpx.HTTPError as exc:
                logger.warning("Failed to register %s: %s", agent_name, exc)

            async def _heartbeat_loop() -> None:
                assert http_client is not None
                while True:
                    await asyncio.sleep(heartbeat_interval)
                    try:
                        hb = await http_client.post(f"{REGISTRY_URL}/agents/{agent_name}/heartbeat")
                        hb.raise_for_status()
                    except httpx.HTTPError as exc:
                        logger.warning("Heartbeat failed for %s: %s", agent_name, exc)

            heartbeat_task = asyncio.create_task(_heartbeat_loop())
            app.state.heartbeat_task = heartbeat_task

        try:
            if extra_lifespan is not None:
                async with extra_lifespan(app):
                    yield
            else:
                yield
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
            if http_client is not None:
                await http_client.aclose()

    return lifespan


def _assemble_starlette_app(
    *,
    agent_card: AgentCard,
    executor: AgentExecutor,
    agent_name: str,
    register_with_registry: bool,
    heartbeat_interval: int,
    registry_card: dict | None,
    extra_lifespan: Callable[[Starlette], AbstractAsyncContextManager[None]] | None = None,
) -> Starlette:
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    routes = [
        Route("/health", health, methods=["GET"]),
        *create_agent_card_routes(agent_card),
        *create_agent_card_routes(agent_card, card_url=LEGACY_CARD_PATH),
        *create_jsonrpc_routes(handler, RPC_PATH, enable_v0_3_compat=True),
    ]
    return Starlette(
        routes=routes,
        lifespan=_make_lifespan(
            agent_name=agent_name,
            register_with_registry=register_with_registry,
            heartbeat_interval=heartbeat_interval,
            registry_card=registry_card,
            extra_lifespan=extra_lifespan,
        ),
    )


def build_a2a_app(
    *,
    agent_card: AgentCard,
    execute_fn: Callable[[dict], Any],
    agent_name: str,
    port: int,
    heartbeat_interval: int = 30,
    registry_card: dict | None = None,
) -> Starlette:
    """Build a complete A2A v1.0 Starlette app with registry self-registration."""
    del port
    executor = SimpleAgentExecutor(execute_fn, agent_name=agent_name)
    return _assemble_starlette_app(
        agent_card=agent_card,
        executor=executor,
        agent_name=agent_name,
        register_with_registry=True,
        heartbeat_interval=heartbeat_interval,
        registry_card=registry_card,
    )


def build_a2a_app_custom(
    *,
    agent_card: AgentCard,
    executor: AgentExecutor,
    agent_name: str = "",
    register_with_registry: bool = False,
    heartbeat_interval: int = 30,
    registry_card: dict | None = None,
    extra_lifespan: Callable[[Starlette], AbstractAsyncContextManager[None]] | None = None,
) -> Starlette:
    """Build an A2A v1.0 Starlette app with a custom AgentExecutor."""
    return _assemble_starlette_app(
        agent_card=agent_card,
        executor=executor,
        agent_name=agent_name,
        register_with_registry=register_with_registry,
        heartbeat_interval=heartbeat_interval,
        registry_card=registry_card,
        extra_lifespan=extra_lifespan,
    )
