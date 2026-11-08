"""A2A v1.0 executor for the Google ADK command agent."""

import asyncio
import logging
import time
from typing import Any

from a2a.helpers import proto_helpers as ph
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import TaskState
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai.types import Content, Part
from opentelemetry import trace

from agents.common.a2a_server import extract_a2a_payload
from agents.common.metrics import (
    error_counter,
    request_counter,
    request_duration,
)

from .agent import _active_customer_id, _send_a2a, get_discovery

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

MAX_EVENTS = 50
LLM_TIMEOUT = 30


class CommandAgentExecutor(AgentExecutor):
    """A2A executor that runs the command agent's ADK LLM loop."""

    def __init__(self, runner: Runner, session_service: InMemorySessionService) -> None:
        self._runner = runner
        self._session_service = session_service

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        with tracer.start_as_current_span("command_agent_execute") as span:
            start_time = time.monotonic()

            payload = extract_a2a_payload(context)
            customer_id = payload.get("customer_id", "")
            input_mode = payload.get("input_mode", "text")
            workflow_type = payload.get("workflow_type", "")

            span.set_attribute("app.customer_id", customer_id)
            span.set_attribute("app.input_mode", input_mode)

            metric_attrs = {
                "input_mode": input_mode,
                "workflow_type": workflow_type,
            }
            request_counter.add(1, metric_attrs)

            task_id = context.task_id or ""
            context_id = context.context_id or ""
            session_id = str(payload.get("session_id") or task_id)

            try:
                if input_mode == "form" and workflow_type and payload.get("form_data"):
                    result = await self._handle_form(
                        customer_id, workflow_type, payload["form_data"], task_id=session_id
                    )
                else:
                    result = await self._handle_text(
                        customer_id, payload.get("text", ""), session_id, context_id
                    )
            except Exception:
                logger.exception("Command agent execution failed")
                error_counter.add(1, metric_attrs)
                result = {
                    "status": "failed",
                    "response": "Sorry, something went wrong processing your request.",
                }
            result["session_id"] = session_id

            duration_ms = (time.monotonic() - start_time) * 1000
            request_duration.record(duration_ms, metric_attrs)

            if getattr(context, "current_task", None) is None and hasattr(context, "message"):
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

            status = result.get("status", "completed")
            if status == "approval_required":
                await updater.requires_input()
            elif status == "failed":
                await updater.failed()
            else:
                await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        await updater.cancel()

    async def _handle_form(
        self,
        customer_id: str,
        workflow_type: str,
        form_data: dict[str, Any],
        *,
        task_id: str = "",
    ) -> dict[str, Any]:
        """Route structured form submission directly to execution agent, bypassing LLM."""
        logger.info("Form submission from %s: %s", customer_id, workflow_type)

        if task_id and hasattr(self._session_service, "get_session"):
            maybe_coro = self._session_service.get_session(
                app_name="command_agent",
                user_id=customer_id,
                session_id=task_id,
            )
            if asyncio.iscoroutine(maybe_coro):
                sess = await maybe_coro
                if sess and getattr(sess, "state", None):
                    sess.state.pop("pending_approval", None)

        discovery = get_discovery()
        if not discovery or workflow_type not in discovery.agents:
            return {
                "status": "failed",
                "response": f"Service '{workflow_type}' is not available.",
            }

        card = discovery.agents[workflow_type]
        agent_url = card.get("url", "")
        payload = {**form_data, "customer_id": customer_id}
        result = await asyncio.to_thread(_send_a2a, agent_url, payload)
        errors_list = result.get("errors")
        if isinstance(errors_list, list) and errors_list:
            message = "; ".join(str(e) for e in errors_list)
        else:
            message = result.get("message") or "Request processed"
        if result.get("status") in ("error", "failed", "refused"):
            return {"status": "failed", "response": message}
        return {"status": "completed", "response": message}

    async def _handle_text(
        self,
        customer_id: str,
        text: str,
        task_id: str,
        context_id: str,
    ) -> dict[str, Any]:
        """Run free-text message through the ADK LLM loop."""
        del context_id
        logger.info(
            "Chat from %s: %s",
            customer_id,
            text[:100],
            extra={"customer_id": customer_id},
        )

        session = await self._session_service.get_session(
            app_name="command_agent",
            user_id=customer_id,
            session_id=task_id,
        )
        if not session:
            session = await self._session_service.create_session(
                app_name="command_agent",
                user_id=customer_id,
                session_id=task_id,
                state={"customer_id": customer_id},
            )
        elif session.state:
            session.state.pop("pending_approval", None)

        message = Content(parts=[Part(text=text)], role="user")
        response_text = ""

        event_count = 0
        token = _active_customer_id.set(customer_id)
        try:
            async with asyncio.timeout(LLM_TIMEOUT):
                async for event in self._runner.run_async(
                    user_id=customer_id,
                    session_id=session.id,
                    new_message=message,
                    state_delta={"pending_approval": None},
                ):
                    event_count += 1
                    if hasattr(event, "content") and event.content and event.content.parts:
                        for part in event.content.parts:
                            if hasattr(part, "text") and part.text:
                                response_text = part.text
                    if event_count >= MAX_EVENTS:
                        logger.warning("Chat hit event cap (%d)", MAX_EVENTS)
                        break
        except TimeoutError:
            logger.warning("Chat timed out for customer %s", customer_id)
            return {
                "status": "failed",
                "response": "The request timed out. Please try again.",
            }
        finally:
            _active_customer_id.reset(token)

        updated_session = await self._session_service.get_session(
            app_name="command_agent",
            user_id=customer_id,
            session_id=session.id,
        )
        pending = (
            (updated_session.state or {}).get("pending_approval")
            if updated_session
            else None
        )

        if pending:
            if updated_session and updated_session.state is not None:
                updated_session.state.pop("pending_approval", None)
            discovery = get_discovery()
            workflow_type = pending["workflow_type"]
            card = discovery.agents.get(workflow_type, {}) if discovery else {}
            ext = card.get("extensions", {})
            schema = ext.get("input_schema", card.get("input_schema", {}))
            display_name = ext.get("display_name", workflow_type)

            return {
                "status": "approval_required",
                "response": response_text,
                "approval_form": {
                    "workflow_type": workflow_type,
                    "agent_name": display_name,
                    "extracted_data": pending["extracted_data"],
                    "input_schema": schema,
                },
            }

        return {"status": "completed", "response": response_text}
