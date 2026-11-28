"""A2A v1.0 `OrchestratorExecutor` managing multi-turn ADK sessions and multi-step plans (§4.2)."""

from __future__ import annotations

import asyncio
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

from bank.common.adk.guardrails import PromptInjectionGuardPlugin
from bank.common.adk.llm import litellm_call_context
from bank.common.clients.control_plane import CatalogEntryModel
from bank.common.events import (
    BlockedAttemptEventData,
    PlanMadeEventData,
    RequestStartedEventData,
)
from bank.common.identity import (
    AGENT_OR_BANK_AUDIENCES,
    IdentityTokenError,
    verify_identity_token,
)
from bank.common.ids import (
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
    new_request_id,
)
from bank.common.policy import PolicyConfig, load_policy_config
from bank.common.templates import format_otp_lockout
from bank.orchestrator.dispatch import SpecialistDispatcher
from bank.orchestrator.models import (
    ActiveStep,
    ExecutionPlan,
    InboundMessagePayload,
    OrchestratorTurnResult,
    PlannedCall,
    StepOutcome,
)
from bank.orchestrator.templates import format_policy_stop
from bank.orchestrator.toolset import FORBIDDEN_TOOL_PARAMS, ServicingToolset

logger = logging.getLogger(__name__)

LLM_TIMEOUT: float = 30.0


def _extract_data_and_text(
    context: RequestContext,
) -> tuple[InboundMessagePayload | None, str]:
    payload: InboundMessagePayload | None = None
    texts: list[str] = []
    msg = getattr(context, "message", None)
    if msg is not None and getattr(msg, "parts", None):
        for item in ph.get_data_parts(msg.parts):
            if isinstance(item, dict):
                payload = InboundMessagePayload.model_validate(item)
                break
        for t in ph.get_text_parts(msg.parts):
            if t:
                texts.append(t)
    return payload, "\n".join(texts).strip()


def _join_with_completed(completed_messages: list[str], tail: str) -> str:
    prefix = "\n\n".join(completed_messages)
    return f"{prefix}\n\n{tail}".strip() if prefix else tail


def _match_form_catalog_entry(
    rows: list[CatalogEntryModel], skill: str
) -> tuple[CatalogEntryModel | None, str]:
    for row in rows:
        card_d = row.card
        card_skills = {
            str(s.get("id")) for s in (card_d.get("skills") or []) if isinstance(s, dict)
        }
        if card_d.get("name") == skill or skill in card_skills:
            ifaces = card_d.get("supportedInterfaces") or card_d.get("supported_interfaces") or []
            if ifaces and isinstance(ifaces[0], dict):
                url = str(ifaces[0].get("url") or "http://localhost")
            else:
                url = str(card_d.get("url") or "http://localhost")
            return row, url
    return None, "http://localhost"


class OrchestratorExecutor(AgentExecutor):
    """Orchestrator A2A executor enforcing identity binding, plan ordering, and approval gates."""

    def __init__(
        self,
        *,
        agent: LlmAgent,
        toolset: ServicingToolset,
        dispatcher: SpecialistDispatcher,
        policy: PolicyConfig | Any | None = None,
    ) -> None:
        self.agent = agent
        self.toolset = toolset
        self.dispatcher = dispatcher
        self.policy: PolicyConfig | Any = policy if policy is not None else load_policy_config()
        self.session_service = InMemorySessionService()
        self.runner = Runner(
            app_name="orchestrator",
            agent=self.agent,
            session_service=self.session_service,
            plugins=[PromptInjectionGuardPlugin(agent_name="orchestrator")],
            auto_create_session=True,
        )
        self._plans: dict[str, ExecutionPlan] = {}
        self._conv_locks: dict[str, asyncio.Lock] = {}

    def _conversation_lock(self, conversation_id: str) -> asyncio.Lock:
        lock = self._conv_locks.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._conv_locks[conversation_id] = lock
        return lock

    def _sort_planned_calls(self, calls: list[PlannedCall]) -> list[PlannedCall]:
        order_index = {name: idx for idx, name in enumerate(self.policy.plan_order)}
        indexed = list(enumerate(calls))
        indexed.sort(key=lambda pair: (order_index.get(pair[1].skill, 999), pair[0]))
        return [item for _, item in indexed]

    def _pause_plan_for_outcome(
        self,
        *,
        conversation_id: str,
        plan: ExecutionPlan,
        next_call: PlannedCall,
        step_res: StepOutcome,
    ) -> OrchestratorTurnResult:
        if step_res.phase == "input_required":
            if step_res.code == "insufficient_funds":
                plan.active_step = None
                if not plan.pending_steps:
                    self._plans.pop(conversation_id, None)
            else:
                plan.active_step = ActiveStep(
                    skill=next_call.skill,
                    agent_name=next_call.agent_name,
                    agent_url=next_call.agent_url,
                    values=dict(next_call.values),
                    phase="input_required",
                    specialist_task_id=step_res.specialist_task_id,
                )
            question = step_res.question or "Additional information is needed."
            return OrchestratorTurnResult(
                status="input_required",
                code=step_res.code,
                response=_join_with_completed(plan.completed_messages, question),
                question=question,
                receipts=list(plan.receipts),
            )

        plan.active_step = ActiveStep(
            skill=next_call.skill,
            agent_name=next_call.agent_name,
            agent_url=next_call.agent_url,
            values=dict(next_call.values),
            phase="awaiting_approval",
            specialist_task_id=step_res.specialist_task_id,
            prepared_values=dict(step_res.prepared_values),
            approval_id=step_res.approval.approval_id if step_res.approval else None,
            approval_card=step_res.approval_card,
        )
        return OrchestratorTurnResult(
            status="input_required",
            response=_join_with_completed(plan.completed_messages, step_res.message),
            approval_card=step_res.approval_card,
            approval_form=step_res.approval_card,
            receipts=list(plan.receipts),
        )

    async def _advance_plan(
        self,
        *,
        conversation_id: str,
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> OrchestratorTurnResult:
        plan = self._plans.get(conversation_id)
        if plan is None:
            return OrchestratorTurnResult(status="completed", response="All steps completed.")

        while plan.pending_steps:
            next_call = plan.pending_steps.pop(0)
            step_res = await self.dispatcher.prepare_and_gate(
                agent_name=next_call.agent_name,
                agent_url=next_call.agent_url,
                skill=next_call.skill,
                values=dict(next_call.values),
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
                conversation_id=conversation_id,
                specialist_task_id=next_call.specialist_task_id,
                user_text=next_call.user_text,
                planned_actions=plan.planned_actions,
            )
            if step_res.phase == "completed":
                plan.completed_messages.append(step_res.message)
                if step_res.receipt is not None:
                    plan.receipts.append(dict(step_res.receipt))
                plan.active_step = None
                continue
            if step_res.phase in {"input_required", "awaiting_approval"}:
                return self._pause_plan_for_outcome(
                    conversation_id=conversation_id,
                    plan=plan,
                    next_call=next_call,
                    step_res=step_res,
                )

            self._plans.pop(conversation_id, None)
            if step_res.phase == "stopped":
                return OrchestratorTurnResult(
                    status="stopped",
                    response=_join_with_completed(plan.completed_messages, step_res.message),
                    handoff=step_res.handoff,
                    receipts=list(plan.receipts),
                )
            return OrchestratorTurnResult(
                status="failed",
                code=step_res.code,
                response=step_res.message or "Request failed.",
                receipts=list(plan.receipts),
            )

        self._plans.pop(conversation_id, None)
        summary_msg = "\n\n".join(plan.completed_messages) or "Request completed."
        return OrchestratorTurnResult(
            status="completed", response=summary_msg, receipts=list(plan.receipts)
        )

    def _handle_approval_locked(self, conversation_id: str) -> OrchestratorTurnResult:
        plan = self._plans.pop(conversation_id, None)
        return OrchestratorTurnResult(
            status="stopped",
            code="otp_locked",
            response=format_otp_lockout(),
            receipts=list(plan.receipts) if plan else [],
        )

    async def _handle_approval_ready(
        self,
        *,
        approval_id: str,
        conversation_id: str,
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> OrchestratorTurnResult:
        plan = self._plans.get(conversation_id)
        active = plan.active_step if plan else None
        if (
            plan is None
            or active is None
            or active.phase != "awaiting_approval"
            or active.approval_id != approval_id
        ):
            return OrchestratorTurnResult(
                status="failed",
                code="no_matching_pending_approval",
                response=f"No active step waiting on approval {approval_id!r}.",
            )

        appr_row = await self.dispatcher.fetch_approval(approval_id)
        if appr_row is None or appr_row.status != "approved" or not appr_row.token:
            return OrchestratorTurnResult(
                status="failed",
                code="approval_not_ready",
                response="Approval has not completed all required steps yet.",
            )

        active.approval_card = None
        exec_res = await self.dispatcher.execute_step(
            agent_name=active.agent_name,
            agent_url=active.agent_url,
            skill=active.skill,
            values=dict(active.prepared_values),
            identity_token=identity_token,
            approval_token=appr_row.token,
            request_id=request_id,
            conversation_id=conversation_id,
            specialist_task_id=active.specialist_task_id,
        )
        if exec_res.phase == "stopped":
            self._plans.pop(conversation_id, None)
            return OrchestratorTurnResult(
                status="stopped",
                code=exec_res.code,
                response=exec_res.message or "Request stopped.",
                handoff=exec_res.handoff,
            )
        if exec_res.phase != "completed":
            self._plans.pop(conversation_id, None)
            return OrchestratorTurnResult(
                status="failed",
                code=exec_res.code,
                response=exec_res.message or "Execution failed.",
            )

        plan.completed_messages.append(exec_res.message)
        if exec_res.receipt is not None:
            plan.receipts.append(dict(exec_res.receipt))
        plan.active_step = None
        return await self._advance_plan(
            conversation_id=conversation_id,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
        )

    async def _reject_unapproved_form_skill(
        self,
        *,
        matched_row: CatalogEntryModel | None,
        skill: str,
        clean_values: dict[str, Any],
        customer_id: str,
        conversation_id: str,
        request_id: str,
    ) -> OrchestratorTurnResult:
        if matched_row is None:
            await self.dispatcher.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(
                    reason="form_skill_not_registered", skill=skill, customer_id=customer_id
                ),
            )
            return OrchestratorTurnResult(
                status="failed",
                code="skill_not_approved",
                response=f"Service '{skill}' is not available.",
            )
        if matched_row.status == "suspended":
            await self.dispatcher.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(
                    reason="vendor_suspended",
                    agent=matched_row.name,
                    skill=skill,
                    customer_id=customer_id,
                ),
            )
            handoff = await self.dispatcher.open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag="vendor_unavailable",
                summary=f"Vendor {matched_row.name} unavailable for {skill}",
                details={"action": skill, "agent": matched_row.name, "values": clean_values},
            )
            return OrchestratorTurnResult(
                status="stopped",
                code="vendor_suspended",
                response=format_policy_stop("vendor_unavailable"),
                handoff=handoff,
            )
        await self.dispatcher.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(
                reason="form_skill_not_approved",
                agent=matched_row.name,
                skill=skill,
                catalog_status=matched_row.status,
                customer_id=customer_id,
            ),
        )
        return OrchestratorTurnResult(
            status="failed",
            code="skill_not_approved",
            response=f"Service '{skill}' is not approved for execution.",
        )

    async def _handle_form_submission(
        self,
        *,
        payload: InboundMessagePayload,
        conversation_id: str,
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> OrchestratorTurnResult:
        skill = str(payload.skill or payload.workflow_type or "")
        raw_form = dict(payload.form_data or payload.values or {})
        clean_values = {k: v for k, v in raw_form.items() if k not in FORBIDDEN_TOOL_PARAMS}

        await self.dispatcher.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="request_started",
            actor_kind="customer",
            actor_id=customer_id,
            identity_token=identity_token,
            data=RequestStartedEventData(channel="web_form", skill=skill),
        )
        matched_row, matched_url = _match_form_catalog_entry(
            await self.toolset.fetch_all_catalog(), skill
        )
        if (
            matched_row is None
            or matched_row.status != "approved"
            or (matched_row.approved_scopes and skill not in matched_row.approved_scopes)
        ):
            return await self._reject_unapproved_form_skill(
                matched_row=matched_row,
                skill=skill,
                clean_values=clean_values,
                customer_id=customer_id,
                conversation_id=conversation_id,
                request_id=request_id,
            )

        self._plans[conversation_id] = ExecutionPlan(
            pending_steps=[
                PlannedCall(
                    skill=skill,
                    agent_name=matched_row.name,
                    agent_url=matched_url,
                    values=clean_values,
                )
            ],
            planned_actions=[skill],
        )
        return await self._advance_plan(
            conversation_id=conversation_id,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
        )

    async def _run_adk_chat_turn(
        self,
        *,
        user_text: str,
        saved_approval_plan: ExecutionPlan | None,
        conversation_id: str,
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> OrchestratorTurnResult:
        await self.dispatcher.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="request_started",
            actor_kind="customer",
            actor_id=customer_id,
            identity_token=identity_token,
            data=RequestStartedEventData(channel="web"),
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
            role="user", parts=[genai_types.Part.from_text(text=user_text or "Hello")]
        )
        text_parts: list[str] = []
        try:
            with litellm_call_context(
                agent_name="orchestrator",
                request_id=request_id,
                conversation_id=conversation_id,
            ):
                async with asyncio.timeout(LLM_TIMEOUT):
                    async for event in self.runner.run_async(
                        user_id=customer_id,
                        session_id=conversation_id,
                        new_message=new_msg,
                        state_delta=state_delta,
                    ):
                        if event.content and event.content.parts:
                            text_parts.extend(p.text for p in event.content.parts if p.text)
        except TimeoutError:
            return OrchestratorTurnResult(
                status="failed",
                code="llm_timeout",
                response=(
                    "The assistant timed out while processing your request. Please try again."
                ),
            )
        except Exception:
            logger.exception("Orchestrator LLM execution failed")
            return OrchestratorTurnResult(
                status="failed",
                code="llm_error",
                response=(
                    "We couldn't complete that request right now. "
                    "Please try again or ask for a banking specialist."
                ),
            )

        return await self._finalize_adk_chat_turn(
            text_parts=text_parts,
            user_text=user_text,
            saved_approval_plan=saved_approval_plan,
            conversation_id=conversation_id,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
        )

    async def _finalize_adk_chat_turn(
        self,
        *,
        text_parts: list[str],
        user_text: str,
        saved_approval_plan: ExecutionPlan | None,
        conversation_id: str,
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> OrchestratorTurnResult:
        session = await self.session_service.get_session(
            app_name="orchestrator", user_id=customer_id, session_id=conversation_id
        )
        sess_state = dict(session.state) if session else {}
        if sess_state.get("halt_turn"):
            halt_reason = str(sess_state.get("halt_reason") or "prompt_injection_blocked")
            await self.dispatcher.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(reason=halt_reason, customer_id=customer_id),
            )
            reply_text = (
                "\n".join(text_parts).strip()
                or "I can only help with your own Springfield Savings accounts under bank policy."
            )
            return OrchestratorTurnResult(
                status="failed",
                code=halt_reason,
                response=reply_text,
            )

        raw_calls = list(sess_state.get("planned_calls") or [])
        if raw_calls:
            sorted_calls = self._sort_planned_calls(
                [PlannedCall.model_validate(c) for c in raw_calls]
            )
            if len(sorted_calls) > 1:
                await self.dispatcher.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="plan_made",
                    data=PlanMadeEventData(actions=[c.skill for c in sorted_calls]),
                )
            self._plans[conversation_id] = ExecutionPlan(
                pending_steps=sorted_calls,
                planned_actions=[c.skill for c in sorted_calls],
            )
            return await self._advance_plan(
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )

        reply_text = "\n".join(text_parts).strip() or "How can I help with your accounts today?"
        requested_handoff = sess_state.get("requested_handoff")
        if not requested_handoff and "best rate" in user_text.lower():
            requested_handoff = "Customer asked whether this is the best savings rate"
        handoff = (
            await self.dispatcher.open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag="handoff",
                summary=str(requested_handoff),
                details={"customer_question": user_text},
            )
            if requested_handoff
            else None
        )
        if saved_approval_plan is not None:
            self._plans[conversation_id] = saved_approval_plan
            active_card = (
                saved_approval_plan.active_step.approval_card
                if saved_approval_plan.active_step
                else None
            )
            return OrchestratorTurnResult(
                status="input_required",
                response=reply_text,
                handoff=handoff,
                approval_card=active_card,
                approval_form=active_card,
            )
        if handoff is not None and "still ready below" in reply_text:
            reply_text = (
                "I can't give rate advice or compare products, so I've opened a handoff "
                "for a banker to follow up with you."
            )
        return OrchestratorTurnResult(status="completed", response=reply_text, handoff=handoff)

    async def _route_authenticated_turn(
        self,
        *,
        payload: InboundMessagePayload | None,
        user_text: str,
        conversation_id: str,
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> OrchestratorTurnResult:
        if payload is not None and payload.event == "approval_locked":
            return self._handle_approval_locked(conversation_id)
        if payload is not None and payload.event == "approval_ready":
            return await self._handle_approval_ready(
                approval_id=str(payload.approval_id or ""),
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )
        if payload is not None and (payload.mode == "form" or payload.workflow_type is not None):
            return await self._handle_form_submission(
                payload=payload,
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )

        existing_plan = self._plans.get(conversation_id)
        active = existing_plan.active_step if existing_plan else None
        if (
            existing_plan is not None
            and active is not None
            and active.phase == "input_required"
            and user_text
        ):
            existing_plan.active_step = None
            existing_plan.pending_steps.insert(
                0,
                PlannedCall(
                    skill=active.skill,
                    agent_name=active.agent_name,
                    agent_url=active.agent_url,
                    values=dict(active.values),
                    specialist_task_id=active.specialist_task_id,
                    user_text=user_text,
                ),
            )
            return await self._advance_plan(
                conversation_id=conversation_id,
                customer_id=customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )

        saved = (
            existing_plan.model_copy(deep=True)
            if existing_plan is not None
            and active is not None
            and active.phase == "awaiting_approval"
            else None
        )
        return await self._run_adk_chat_turn(
            user_text=user_text,
            saved_approval_plan=saved,
            conversation_id=conversation_id,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
        )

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
            id_claims = verify_identity_token(
                identity_token,
                expected_role="customer",
                expected_audience=AGENT_OR_BANK_AUDIENCES,
            )
        except IdentityTokenError as exc:
            await self._emit(
                updater,
                OrchestratorTurnResult(
                    status="failed",
                    code="invalid_identity_token",
                    response=f"Authentication required: {exc}",
                ),
            )
            return

        payload, user_text = _extract_data_and_text(context)
        if not user_text and payload is not None and payload.message:
            user_text = payload.message.strip()

        async with self._conversation_lock(conversation_id):
            res = await self._route_authenticated_turn(
                payload=payload,
                user_text=user_text,
                conversation_id=conversation_id,
                customer_id=id_claims.sub,
                identity_token=identity_token,
                request_id=request_id,
            )
        await self._emit(updater, res)

    @staticmethod
    async def _emit(updater: TaskUpdater, result: OrchestratorTurnResult) -> None:
        payload = result.model_dump(mode="json")
        await updater.add_artifact(
            [ph.new_data_part(payload)], name="orchestrator_result", last_chunk=True
        )
        msg = updater.new_agent_message([ph.new_text_part(result.response or result.status)])
        if result.status == "input_required":
            await updater.requires_input(message=msg)
        elif result.status == "failed":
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
