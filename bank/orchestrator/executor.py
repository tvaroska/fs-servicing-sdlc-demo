"""A2A v1.0 `OrchestratorExecutor` managing multi-turn ADK sessions and multi-step plans (§4.2)."""

from __future__ import annotations

import asyncio
import copy
import logging
from typing import Any

from a2a.helpers import proto_helpers as ph
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import TaskState
from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types as genai_types

from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.ids import (
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
    new_request_id,
)
from bank.common.llm import set_litellm_context
from bank.control_plane.policy import PolicyEngine
from bank.orchestrator.dispatch import SpecialistDispatcher
from bank.orchestrator.templates import format_otp_lockout, format_policy_stop
from bank.orchestrator.toolset import FORBIDDEN_TOOL_PARAMS, ServicingToolset
from model_gateway.scripted import ScriptedGatewayLlm

logger = logging.getLogger(__name__)

LLM_TIMEOUT: float = 30.0


def _extract_data_and_text(context: RequestContext) -> tuple[dict[str, Any] | None, str]:
    data_payload: dict[str, Any] | None = None
    texts: list[str] = []
    msg = getattr(context, "message", None)
    if msg is not None and getattr(msg, "parts", None):
        for item in ph.get_data_parts(msg.parts):
            if isinstance(item, dict):
                data_payload = dict(item)
                break
        for t in ph.get_text_parts(msg.parts):
            if t:
                texts.append(t)
    return data_payload, "\n".join(texts).strip()


class OrchestratorExecutor(AgentExecutor):
    """Orchestrator A2A executor enforcing identity binding, plan ordering, and approval gates."""

    def __init__(
        self,
        *,
        agent: LlmAgent,
        toolset: ServicingToolset,
        dispatcher: SpecialistDispatcher,
        policy: PolicyEngine | None = None,
    ) -> None:
        self.agent = agent
        self.toolset = toolset
        self.dispatcher = dispatcher
        self.policy = policy or PolicyEngine()
        self.session_service = InMemorySessionService()
        self.runner = Runner(
            app_name="orchestrator",
            agent=self.agent,
            session_service=self.session_service,
            auto_create_session=True,
        )
        self._plans: dict[str, dict[str, Any]] = {}

    def _sort_planned_calls(self, calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        order_list = self.policy.plan_order
        order_index = {name: idx for idx, name in enumerate(order_list)}
        indexed: list[tuple[int, dict[str, Any]]] = list(enumerate(calls))
        indexed.sort(key=lambda pair: (order_index.get(str(pair[1].get("skill")), 999), pair[0]))
        return [item for _, item in indexed]

    async def _advance_plan(
        self,
        *,
        conversation_id: str,
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> dict[str, Any]:
        plan = self._plans.get(conversation_id)
        if plan is None:
            return {
                "status": "completed",
                "response": "All steps completed.",
                "approval_card": None,
            }

        pending: list[dict[str, Any]] = plan["pending_steps"]
        completed_messages: list[str] = plan["completed_messages"]
        receipts: list[dict[str, Any]] = plan["receipts"]

        while pending:
            next_call = pending.pop(0)
            step_res = await self.dispatcher.prepare_and_gate(
                agent_name=str(next_call["agent_name"]),
                agent_url=str(next_call["agent_url"]),
                skill=str(next_call["skill"]),
                values=dict(next_call.get("values") or {}),
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
                conversation_id=conversation_id,
                specialist_task_id=next_call.get("specialist_task_id"),
                user_text=next_call.get("user_text"),
            )
            phase = step_res["phase"]

            if phase == "completed":
                completed_messages.append(str(step_res["message"]))
                if step_res.get("receipt"):
                    receipts.append(dict(step_res["receipt"]))
                plan["active_step"] = None
                continue

            if phase == "input_required":
                if step_res.get("code") == "insufficient_funds":
                    plan["active_step"] = None
                    if not pending:
                        self._plans.pop(conversation_id, None)
                else:
                    plan["active_step"] = {
                        **next_call,
                        "phase": "input_required",
                        "specialist_task_id": step_res["specialist_task_id"],
                    }
                prefix = "\n\n".join(completed_messages)
                question = str(step_res["question"])
                full_msg = f"{prefix}\n\n{question}".strip() if prefix else question
                return {
                    "status": "input_required",
                    "code": step_res.get("code"),
                    "response": full_msg,
                    "question": question,
                    "approval_card": None,
                    "receipts": list(receipts),
                }

            if phase == "awaiting_approval":
                plan["active_step"] = {
                    **next_call,
                    "phase": "awaiting_approval",
                    "specialist_task_id": step_res["specialist_task_id"],
                    "prepared_values": step_res["prepared_values"],
                    "approval_id": step_res["approval"]["approval_id"],
                    "approval_card": step_res["approval_card"],
                }
                prefix = "\n\n".join(completed_messages)
                prompt_msg = str(step_res["message"])
                full_msg = f"{prefix}\n\n{prompt_msg}".strip() if prefix else prompt_msg
                return {
                    "status": "input_required",
                    "response": full_msg,
                    "approval_card": step_res["approval_card"],
                    "approval_form": step_res["approval_card"],
                    "receipts": list(receipts),
                }

            if phase == "stopped":
                self._plans.pop(conversation_id, None)
                prefix = "\n\n".join(completed_messages)
                stop_msg = str(step_res["message"])
                full_msg = f"{prefix}\n\n{stop_msg}".strip() if prefix else stop_msg
                return {
                    "status": "stopped",
                    "response": full_msg,
                    "handoff": step_res.get("handoff"),
                    "approval_card": None,
                    "receipts": list(receipts),
                }

            self._plans.pop(conversation_id, None)
            return {
                "status": "failed",
                "code": step_res.get("code"),
                "response": str(step_res.get("message") or "Request failed."),
                "approval_card": None,
                "receipts": list(receipts),
            }

        self._plans.pop(conversation_id, None)
        summary_msg = "\n\n".join(completed_messages) or "Request completed."
        return {
            "status": "completed",
            "response": summary_msg,
            "approval_card": None,
            "receipts": list(receipts),
        }

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or "task-orch-default"
        context_id = context.context_id or task_id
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
        request_id = str(req_meta.get(META_REQUEST_ID) or new_request_id())
        conversation_id = str(req_meta.get(META_CONVERSATION_ID) or context_id)
        identity_token = str(req_meta.get(META_IDENTITY) or "")

        try:
            id_claims = verify_identity_token(identity_token, expected_role="customer")
        except IdentityTokenError as exc:
            await self._emit(
                updater,
                {
                    "status": "failed",
                    "code": "invalid_identity_token",
                    "response": f"Authentication required: {exc}",
                    "approval_card": None,
                },
            )
            return

        customer_id = id_claims.sub
        raw_data, user_text = _extract_data_and_text(context)
        if not user_text and isinstance(raw_data, dict):
            user_text = str(raw_data.get("message") or "").strip()

        # Case 0: Halting plan after 3-strike OTP lockout (`{"event": "approval_locked"}`)
        if isinstance(raw_data, dict) and raw_data.get("event") == "approval_locked":
            plan = self._plans.pop(conversation_id, None)
            existing_receipts = list(plan.get("receipts") or []) if plan else []
            await self._emit(
                updater,
                {
                    "status": "stopped",
                    "code": "otp_locked",
                    "response": format_otp_lockout(),
                    "approval_card": None,
                    "receipts": existing_receipts,
                },
            )
            return

        # Case 1: Resuming after approval completion (`{"event": "approval_ready"}`)
        if isinstance(raw_data, dict) and raw_data.get("event") == "approval_ready":
            approval_id = str(raw_data.get("approval_id") or "")
            plan = self._plans.get(conversation_id)
            active = plan.get("active_step") if plan else None
            if (
                plan is None
                or active is None
                or active.get("phase") != "awaiting_approval"
                or active.get("approval_id") != approval_id
            ):
                await self._emit(
                    updater,
                    {
                        "status": "failed",
                        "code": "no_matching_pending_approval",
                        "response": f"No active step waiting on approval {approval_id!r}.",
                        "approval_card": None,
                    },
                )
                return

            appr_row = await self.dispatcher.fetch_approval(approval_id)
            if (
                appr_row is None
                or appr_row.get("status") != "approved"
                or not appr_row.get("token")
            ):
                await self._emit(
                    updater,
                    {
                        "status": "failed",
                        "code": "approval_not_ready",
                        "response": "Approval has not completed all required steps yet.",
                        "approval_card": None,
                    },
                )
                return

            active["approval_card"] = None
            exec_res = await self.dispatcher.execute_step(
                agent_name=str(active["agent_name"]),
                agent_url=str(active["agent_url"]),
                skill=str(active["skill"]),
                values=dict(active["prepared_values"]),
                identity_token=identity_token,
                approval_token=str(appr_row["token"]),
                request_id=request_id,
                conversation_id=conversation_id,
                specialist_task_id=active.get("specialist_task_id"),
            )
            if exec_res["phase"] == "stopped":
                self._plans.pop(conversation_id, None)
                await self._emit(
                    updater,
                    {
                        "status": "stopped",
                        "code": exec_res.get("code"),
                        "response": str(exec_res.get("message") or "Request stopped."),
                        "handoff": exec_res.get("handoff"),
                        "approval_card": None,
                    },
                )
                return

            if exec_res["phase"] != "completed":
                self._plans.pop(conversation_id, None)
                await self._emit(
                    updater,
                    {
                        "status": "failed",
                        "code": exec_res.get("code"),
                        "response": str(exec_res.get("message") or "Execution failed."),
                        "approval_card": None,
                    },
                )
                return

            plan["completed_messages"].append(str(exec_res["message"]))
            if exec_res.get("receipt"):
                plan["receipts"].append(dict(exec_res["receipt"]))
            plan["active_step"] = None

            out = await self._advance_plan(
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )
            await self._emit(updater, out)
            return

        # Case 2: Direct form submission (`mode == "form"`, Step 2.d)
        if isinstance(raw_data, dict) and (
            raw_data.get("mode") == "form" or "workflow_type" in raw_data
        ):
            skill = str(raw_data.get("skill") or raw_data.get("workflow_type") or "")
            raw_form = dict(raw_data.get("form_data") or raw_data.get("values") or {})
            clean_values = {
                k: v for k, v in raw_form.items() if k not in FORBIDDEN_TOOL_PARAMS
            }

            await self.dispatcher.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="request_started",
                actor_kind="customer",
                actor_id=customer_id,
                identity_token=identity_token,
                data={"channel": "web_form", "skill": skill},
            )

            all_catalog_rows = await self.toolset.fetch_all_catalog()
            matched_row: dict[str, Any] | None = None
            matched_url = "http://localhost"
            for row in all_catalog_rows:
                card_d = row.get("card") or {}
                card_skills = {
                    str(s.get("id")) for s in (card_d.get("skills") or []) if isinstance(s, dict)
                }
                if card_d.get("name") == skill or skill in card_skills:
                    matched_row = row
                    ifaces = card_d.get("supportedInterfaces") or []
                    if ifaces:
                        matched_url = str(ifaces[0].get("url") or "http://localhost")
                    elif card_d.get("url"):
                        matched_url = str(card_d["url"])
                    break

            if matched_row is None:
                await self.dispatcher.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="blocked_attempt",
                    data={
                        "reason": "form_skill_not_registered",
                        "skill": skill,
                        "customer_id": customer_id,
                    },
                )
                await self._emit(
                    updater,
                    {
                        "status": "failed",
                        "code": "skill_not_approved",
                        "response": f"Service '{skill}' is not available.",
                        "approval_card": None,
                    },
                )
                return

            row_name = str(matched_row.get("name") or skill)
            row_status = str(matched_row.get("status") or "")
            approved_scopes = dict(matched_row.get("approved_scopes") or {})

            if row_status == "suspended":
                await self.dispatcher.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="blocked_attempt",
                    data={
                        "reason": "vendor_suspended",
                        "agent": row_name,
                        "skill": skill,
                        "customer_id": customer_id,
                    },
                )
                msg = format_policy_stop("vendor_unavailable")
                handoff = await self.dispatcher._open_policy_stop_handoff(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    customer_id=customer_id,
                    tag="vendor_unavailable",
                    summary=f"Vendor {row_name} unavailable for {skill}",
                    details={"action": skill, "agent": row_name, "values": clean_values},
                )
                await self._emit(
                    updater,
                    {
                        "status": "stopped",
                        "code": "vendor_suspended",
                        "response": msg,
                        "handoff": handoff,
                        "approval_card": None,
                    },
                )
                return

            if row_status != "approved" or (approved_scopes and skill not in approved_scopes):
                await self.dispatcher.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="blocked_attempt",
                    data={
                        "reason": "form_skill_not_approved",
                        "agent": row_name,
                        "skill": skill,
                        "catalog_status": row_status,
                        "customer_id": customer_id,
                    },
                )
                await self._emit(
                    updater,
                    {
                        "status": "failed",
                        "code": "skill_not_approved",
                        "response": f"Service '{skill}' is not approved for execution.",
                        "approval_card": None,
                    },
                )
                return

            self._plans[conversation_id] = {
                "active_step": None,
                "pending_steps": [
                    {
                        "skill": skill,
                        "agent_name": row_name,
                        "agent_url": matched_url,
                        "values": clean_values,
                    }
                ],
                "completed_messages": [],
                "receipts": [],
            }
            out = await self._advance_plan(
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )
            await self._emit(updater, out)
            return

        # Case 3: Active specialist follow-up (`input_required`)
        existing_plan = self._plans.get(conversation_id)
        active = existing_plan.get("active_step") if existing_plan else None
        if (
            existing_plan is not None
            and active is not None
            and active.get("phase") == "input_required"
            and user_text
        ):
            resumed_step = {
                **active,
                "user_text": user_text,
            }
            existing_plan["active_step"] = None
            existing_plan["pending_steps"].insert(0, resumed_step)
            out = await self._advance_plan(
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )
            await self._emit(updater, out)
            return

        saved_approval_plan = (
            copy.deepcopy(existing_plan)
            if existing_plan is not None
            and active is not None
            and active.get("phase") == "awaiting_approval"
            else None
        )

        # Case 4: Normal conversational turn via ADK Runner
        await self.dispatcher.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="request_started",
            actor_kind="customer",
            actor_id=customer_id,
            identity_token=identity_token,
            data={"channel": "web"},
        )

        if isinstance(self.agent.model, ScriptedGatewayLlm):
            self.agent.model.set_context(
                request_id=request_id,
                conversation_id=conversation_id,
            )
        else:
            set_litellm_context(
                self.agent.model,
                agent_name="orchestrator",
                request_id=request_id,
                conversation_id=conversation_id,
            )

        state_delta: dict[str, Any] = {
            "customer_id": customer_id,
            "identity_token": identity_token,
            "request_id": request_id,
            "conversation_id": conversation_id,
            "planned_calls": [],
            "requested_handoff": None,
        }
        new_msg = genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=user_text or "Hello")],
        )

        text_parts: list[str] = []
        try:
            async with asyncio.timeout(LLM_TIMEOUT):
                async for event in self.runner.run_async(
                    user_id=customer_id,
                    session_id=conversation_id,
                    new_message=new_msg,
                    state_delta=state_delta,
                ):
                    if event.content and event.content.parts:
                        for p in event.content.parts:
                            if p.text:
                                text_parts.append(p.text)
        except TimeoutError:
            await self._emit(
                updater,
                {
                    "status": "failed",
                    "code": "llm_timeout",
                    "response": (
                        "The assistant timed out while processing your request. "
                        "Please try again."
                    ),
                    "approval_card": None,
                },
            )
            return
        except Exception as exc:
            logger.exception("Orchestrator LLM execution failed")
            await self._emit(
                updater,
                {
                    "status": "failed",
                    "code": "llm_error",
                    "response": f"Unable to process request: {exc}",
                    "approval_card": None,
                },
            )
            return

        session = await self.session_service.get_session(
            app_name="orchestrator",
            user_id=customer_id,
            session_id=conversation_id,
        )
        sess_state = dict(session.state) if session else {}
        planned_calls = list(sess_state.get("planned_calls") or [])
        requested_handoff = sess_state.get("requested_handoff")

        if planned_calls:
            sorted_calls = self._sort_planned_calls(planned_calls)
            if len(sorted_calls) > 1:
                await self.dispatcher.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="plan_made",
                    actor_kind="service",
                    actor_id="orchestrator",
                    data={"actions": [str(c["skill"]) for c in sorted_calls]},
                )
            self._plans[conversation_id] = {
                "active_step": None,
                "pending_steps": sorted_calls,
                "completed_messages": [],
                "receipts": [],
            }
            out = await self._advance_plan(
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )
            await self._emit(updater, out)
            return

        reply_text = "\n".join(text_parts).strip() or "How can I help with your accounts today?"
        if requested_handoff:
            handoff_reason = str(requested_handoff)
            handoff = await self.dispatcher._open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag="handoff",
                summary=handoff_reason,
                details={"customer_question": user_text},
            )
            if saved_approval_plan is not None:
                self._plans[conversation_id] = saved_approval_plan
                active_card = (saved_approval_plan.get("active_step") or {}).get("approval_card")
                await self._emit(
                    updater,
                    {
                        "status": "input_required",
                        "response": reply_text,
                        "handoff": handoff,
                        "approval_card": active_card,
                        "approval_form": active_card,
                    },
                )
                return
            await self._emit(
                updater,
                {
                    "status": "completed",
                    "response": reply_text,
                    "handoff": handoff,
                    "approval_card": None,
                    "approval_form": None,
                },
            )
            return

        if saved_approval_plan is not None:
            self._plans[conversation_id] = saved_approval_plan
            active_card = (saved_approval_plan.get("active_step") or {}).get("approval_card")
            await self._emit(
                updater,
                {
                    "status": "input_required",
                    "response": reply_text,
                    "approval_card": active_card,
                    "approval_form": active_card,
                },
            )
            return

        await self._emit(
            updater,
            {
                "status": "completed",
                "response": reply_text,
                "approval_card": None,
                "approval_form": None,
            },
        )

    @staticmethod
    async def _emit(updater: TaskUpdater, payload: dict[str, Any]) -> None:
        await updater.add_artifact(
            [ph.new_data_part(payload)],
            name="orchestrator_result",
            last_chunk=True,
        )
        status = str(payload.get("status") or "completed")
        summary = str(payload.get("response") or status)
        msg = updater.new_agent_message([ph.new_text_part(summary)])
        if status == "input_required":
            await updater.requires_input(message=msg)
        elif status == "failed":
            await updater.failed(message=msg)
        else:
            await updater.complete(message=msg)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(
            event_queue,
            context.task_id or "task-orch-default",
            context.context_id or "ctx-orch-default",
        )
        await updater.cancel()
