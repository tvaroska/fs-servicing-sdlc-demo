"""Orchestrator prepare -> policy -> approval -> execute dispatcher (Build Plan §4.2, `ADR-012`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from bank.common.clients import (
    A2AClient,
    ControlPlaneClient,
    CoreClient,
    EgressClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.clients.control_plane import (
    ApprovalRecordModel,
    CatalogEntryModel,
    HandoffRecordModel,
    PolicyDecisionModel,
)
from bank.common.events import (
    AgentCalledEventData,
    AgentOutboundWrite,
    AgentResultEventData,
    AuditEventCreate,
    AuditEventType,
    BlockedAttemptEventData,
    EventActor,
    ReceiptEventData,
    serialize_event_data,
)
from bank.common.servicing import ServiceResult, ServicingPayload
from bank.orchestrator.a2a_wire import (
    build_a2a_rpc_body,
    extract_specialist_result,
    resolve_vendor_card_values,
    safe_customer_sub,
)
from bank.orchestrator.models import (
    CatalogVersionStamps,
    StepOutcome,
    VendorResolution,
)
from bank.orchestrator.outcomes import (
    BLOCKED_PREPARE_CODES,
    VENDOR_UNAVAILABLE_CODES,
    attach_approval_jti_to_receipt,
    build_approval_card_outcome,
    build_insufficient_funds_outcome,
)
from bank.orchestrator.templates import (
    format_policy_stop,
    format_receipt_confirmation,
)

ActorKind = Literal["service", "customer", "staff"]


class SpecialistDispatcher:
    """Dispatches `prepare` and `execute` A2A calls to specialists and coordinates approvals."""

    def __init__(
        self,
        *,
        control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        core_client: CoreClient | httpx.AsyncClient | None = None,
        core_url: str | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        records_url: str | None = None,
        egress_client: EgressClient | httpx.AsyncClient | None = None,
        egress_url: str | None = None,
        specialist_clients: Mapping[str, httpx.AsyncClient] | None = None,
    ) -> None:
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
        self.egress_client = EgressClient.coerce(
            egress_client,
            base_url=egress_url,
            caller_agent="orchestrator",
        )
        self.a2a_client = A2AClient(
            named_clients=specialist_clients,
            caller_agent="orchestrator",
        )
        self.specialist_clients: dict[str, httpx.AsyncClient] = dict(specialist_clients or {})

    async def aclose(self) -> None:
        await self.a2a_client.aclose()

    async def _fetch_catalog_versions(self) -> CatalogVersionStamps:
        rows = await self.cp_client.list_approved_catalog()
        return CatalogVersionStamps(
            agent_cards={r.name: r.card_sha for r in rows},
            image_digests={r.name: r.image_digest for r in rows},
        )

    async def record_event(
        self,
        *,
        request_id: str,
        conversation_id: str,
        event_type: AuditEventType,
        actor_kind: ActorKind = "service",
        actor_id: str = "orchestrator",
        identity_token: str | None = None,
        data: BaseModel | Mapping[str, Any],
    ) -> None:
        versions = await self._fetch_catalog_versions()
        payload = AuditEventCreate(
            request_id=request_id,
            conversation_id=conversation_id,
            type=event_type,
            actor=EventActor(kind=actor_kind, id=actor_id),
            data=serialize_event_data(data),
            versions=versions.model_dump(mode="json"),
        )
        await self.records_client.append_event(
            payload,
            identity_token=identity_token if actor_kind == "customer" else None,
        )

    async def _log_outbound(
        self,
        *,
        request_id: str,
        conversation_id: str,
        agent: str,
        task_id: str,
        mode: str,
        skill: str,
        status: str,
    ) -> None:
        await self.records_client.log_agent_outbound(
            AgentOutboundWrite(
                request_id=request_id,
                conversation_id=conversation_id,
                agent=agent,
                task_id=task_id,
                mode=mode,
                skill=skill,
                status=status,
            )
        )

    async def _lookup_catalog_entry(self, agent_name: str) -> CatalogEntryModel | None:
        entries = await self.cp_client.list_catalog()
        return next((e for e in entries if e.name == agent_name), None)

    async def _is_vendor_agent(self, agent_name: str) -> bool:
        entry = await self._lookup_catalog_entry(agent_name)
        return bool(entry and entry.kind == "vendor")

    async def call_specialist(
        self,
        *,
        agent_name: str,
        agent_url: str,
        payload: ServicingPayload,
        identity_token: str,
        request_id: str,
        conversation_id: str,
        approval_token: str | None = None,
        task_id: str | None = None,
        user_text: str | None = None,
    ) -> tuple[ServiceResult, str]:
        """Send an A2A v1.0 `SendMessage` request to a specialist and parse `ServiceResult`."""
        rpc_body = build_a2a_rpc_body(
            payload=payload,
            conversation_id=conversation_id,
            identity_token=identity_token,
            request_id=request_id,
            approval_token=approval_token,
            user_text=user_text,
        )
        await self.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="agent_called",
            data=AgentCalledEventData(agent=agent_name, skill=payload.skill, mode=payload.mode),
        )

        is_vendor = await self._is_vendor_agent(agent_name)
        try:
            if is_vendor:
                vendor_env = await self.egress_client.call_vendor_a2a(
                    agent_name,
                    rpc_body=rpc_body,
                    identity_token=identity_token,
                    request_id=request_id,
                    conversation_id=conversation_id,
                )
                body = vendor_env.model_dump(mode="json", exclude_none=True)
            else:
                a2a_env = await self.a2a_client.send_rpc(
                    target_name=agent_name, target_url=agent_url, rpc_body=rpc_body
                )
                body = a2a_env.model_dump(mode="json", exclude_none=True)
        except ServiceClientError as exc:
            err_res = ServiceResult(
                status="refused", code=exc.code or "specialist_http_error", errors=[exc.message]
            )
            await self._log_outbound(
                request_id=request_id,
                conversation_id=conversation_id,
                agent=agent_name,
                task_id=task_id or "task_error",
                mode=payload.mode,
                skill=payload.skill,
                status="refused",
            )
            return err_res, task_id or "task_error"

        parsed, resolved_task_id = extract_specialist_result(
            body, agent_name=agent_name, fallback_task_id=task_id
        )
        await self._log_outbound(
            request_id=request_id,
            conversation_id=conversation_id,
            agent=agent_name,
            task_id=resolved_task_id,
            mode=payload.mode,
            skill=payload.skill,
            status=parsed.status,
        )
        if parsed.code != "specialist_rpc_error":
            await self.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="agent_result",
                data=AgentResultEventData(
                    agent=agent_name,
                    skill=payload.skill,
                    mode=payload.mode,
                    status=parsed.status,
                    code=parsed.code,
                ),
            )
        return parsed, resolved_task_id

    async def _create_approval_and_send_otp(
        self,
        *,
        request_id: str,
        conversation_id: str,
        customer_id: str,
        specialist: str,
        action: str,
        values: dict[str, Any],
        facts: dict[str, Any],
        required_steps: list[str],
        identity_token: str,
        planned_actions: list[str] | None = None,
    ) -> ApprovalRecordModel:
        appr = await self.cp_client.create_approval(
            request_id=request_id,
            conversation_id=conversation_id,
            customer_id=customer_id,
            specialist=specialist,
            action=action,
            values=values,
            facts=facts,
            planned_actions=planned_actions,
            identity_token=identity_token,
        )
        completed_types = {str(s.get("type")) for s in appr.completed_steps}
        if "otp" in required_steps and "otp" not in completed_types:
            await self.cp_client.send_otp(appr.approval_id)
            refreshed = await self.fetch_approval(appr.approval_id)
            if refreshed is not None:
                return refreshed
        return appr

    async def open_policy_stop_handoff(
        self,
        *,
        request_id: str,
        conversation_id: str,
        customer_id: str,
        tag: str,
        summary: str,
        details: dict[str, Any],
    ) -> HandoffRecordModel:
        return await self.cp_client.create_handoff(
            request_id=request_id,
            conversation_id=conversation_id,
            customer_id=customer_id,
            tag=tag,
            summary=summary,
            details=details,
        )

    async def fetch_approval(self, approval_id: str) -> ApprovalRecordModel | None:
        try:
            return await self.cp_client.get_approval(approval_id)
        except ServiceClientError:
            return None

    async def _resolve_vendor_values(
        self,
        *,
        agent_name: str,
        skill: str,
        values: dict[str, Any],
        customer_id: str,
        identity_token: str,
        request_id: str,
        conversation_id: str,
    ) -> VendorResolution:
        if not await self._is_vendor_agent(agent_name):
            return VendorResolution(values=dict(values))
        resolved = await resolve_vendor_card_values(
            self.core_client,
            skill=skill,
            values=values,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
        )
        if resolved.error and resolved.error.code == "card_not_owned_by_customer":
            await self.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(
                    reason="card_not_owned_by_customer", skill=skill, customer_id=customer_id
                ),
            )
        return resolved

    async def _handle_prepare_refusal(
        self,
        *,
        prep_res: ServiceResult,
        agent_name: str,
        agent_url: str,
        skill: str,
        task_id: str,
        effective_values: dict[str, Any],
        customer_id: str,
        request_id: str,
        conversation_id: str,
    ) -> StepOutcome:
        if prep_res.code in VENDOR_UNAVAILABLE_CODES:
            handoff = await self.open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag="vendor_unavailable",
                summary=f"Vendor {agent_name} unavailable for {skill}",
                details={"action": skill, "agent": agent_name, "values": effective_values},
            )
            return StepOutcome(
                phase="stopped",
                skill=skill,
                agent_name=agent_name,
                message=format_policy_stop("vendor_unavailable"),
                handoff=handoff,
                result=prep_res,
            )

        if prep_res.code == "insufficient_funds" and prep_res.facts:
            return build_insufficient_funds_outcome(
                prep_res=prep_res,
                agent_name=agent_name,
                agent_url=agent_url,
                skill=skill,
                task_id=task_id,
                effective_values=effective_values,
            )

        if prep_res.code in BLOCKED_PREPARE_CODES:
            await self.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(
                    reason=prep_res.code, agent=agent_name, skill=skill, customer_id=customer_id
                ),
            )
        return StepOutcome(
            phase="refused",
            skill=skill,
            agent_name=agent_name,
            code=prep_res.code,
            message="; ".join(prep_res.errors) if prep_res.errors else "Request was refused.",
            result=prep_res,
        )

    async def _decide_step_policy(
        self,
        *,
        skill: str,
        agent_name: str,
        prepared_values: dict[str, Any],
        combined_facts: dict[str, Any],
        customer_id: str,
        identity_token: str,
        request_id: str,
        conversation_id: str,
    ) -> tuple[PolicyDecisionModel | None, StepOutcome | None]:
        try:
            decision = await self.cp_client.decide_policy(
                action=skill,
                facts=combined_facts,
                values=prepared_values,
                customer_id=customer_id,
                conversation_id=conversation_id,
                identity_token=identity_token,
                request_id=request_id,
            )
        except ServiceClientError as exc:
            await self.open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag="handoff",
                summary=f"Policy decision service error on {skill}",
                details={"action": skill, "error": exc.message},
            )
            return None, StepOutcome(
                phase="refused",
                skill=skill,
                agent_name=agent_name,
                code="policy_unavailable",
                message="Unable to verify policy requirements right now. Please try again.",
            )

        if not decision.stopped:
            return decision, None

        tag = str(decision.stop_tag or "fraud_case")
        reasons = list(decision.reasons)
        stop_reason = str(decision.stop_reason or "; ".join(reasons) or tag)
        handoff = await self.open_policy_stop_handoff(
            request_id=request_id,
            conversation_id=conversation_id,
            customer_id=customer_id,
            tag=tag,
            summary=f"Policy stop on {skill}: {stop_reason}",
            details={"action": skill, "values": prepared_values, "reasons": reasons},
        )
        return None, StepOutcome(
            phase="stopped",
            skill=skill,
            agent_name=agent_name,
            message=format_policy_stop(tag, reasons),
            handoff=handoff,
            decision=decision,
        )

    async def _gate_prepared_step(
        self,
        *,
        prep_res: ServiceResult,
        agent_name: str,
        agent_url: str,
        skill: str,
        task_id: str,
        effective_values: dict[str, Any],
        customer_id: str,
        identity_token: str,
        request_id: str,
        conversation_id: str,
        planned_actions: list[str] | None = None,
    ) -> StepOutcome:
        prepared_values = dict(prep_res.values or effective_values)
        combined_facts = {**prepared_values, **(prep_res.facts or {})}
        decision, stop_outcome = await self._decide_step_policy(
            skill=skill,
            agent_name=agent_name,
            prepared_values=prepared_values,
            combined_facts=combined_facts,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
        )
        if stop_outcome is not None or decision is None:
            return stop_outcome or StepOutcome(
                phase="refused", skill=skill, agent_name=agent_name, code="policy_unavailable"
            )

        if not decision.required_steps:
            return await self.execute_step(
                agent_name=agent_name,
                agent_url=agent_url,
                skill=skill,
                values=prepared_values,
                identity_token=identity_token,
                approval_token=None,
                request_id=request_id,
                conversation_id=conversation_id,
                specialist_task_id=task_id,
            )

        approval = await self._create_approval_and_send_otp(
            request_id=request_id,
            conversation_id=conversation_id,
            customer_id=customer_id,
            specialist=agent_name,
            action=skill,
            values=prepared_values,
            facts=combined_facts,
            required_steps=list(decision.required_steps),
            identity_token=identity_token,
            planned_actions=planned_actions,
        )
        return build_approval_card_outcome(
            prep_res=prep_res,
            approval=approval,
            agent_name=agent_name,
            agent_url=agent_url,
            skill=skill,
            task_id=task_id,
            request_id=request_id,
            prepared_values=prepared_values,
        )

    async def prepare_and_gate(
        self,
        *,
        agent_name: str,
        agent_url: str,
        skill: str,
        values: dict[str, Any],
        customer_id: str,
        identity_token: str,
        request_id: str,
        conversation_id: str,
        specialist_task_id: str | None = None,
        user_text: str | None = None,
        planned_actions: list[str] | None = None,
    ) -> StepOutcome:
        """Run `prepare`, evaluate policy fail-closed, and pause, stop, or execute."""
        resolved = await self._resolve_vendor_values(
            agent_name=agent_name,
            skill=skill,
            values=values,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
        )
        if resolved.error is not None or resolved.values is None:
            ref = resolved.error or ServiceResult(
                status="refused", code="invalid_vendor_values", errors=["Invalid card request."]
            )
            return StepOutcome(
                phase="refused",
                skill=skill,
                agent_name=agent_name,
                code=ref.code,
                message="; ".join(ref.errors) if ref.errors else "Request was refused.",
                result=ref,
            )

        prepare_payload_values = dict(resolved.values)
        if skill == "replace_card" and await self._is_vendor_agent(agent_name):
            # EGRESS-01 (CR-2): send only opaque card_token in vendor prepare (no PII pre-consent).
            prepare_payload_values.pop("mailing_address", None)

        prep_res, task_id = await self.call_specialist(
            agent_name=agent_name,
            agent_url=agent_url,
            payload=ServicingPayload(mode="prepare", skill=skill, values=prepare_payload_values),
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
            task_id=specialist_task_id,
            user_text=user_text,
        )
        if (
            skill == "replace_card"
            and prep_res.status == "ready"
            and "mailing_address" in resolved.values
        ):
            merged_prep_values = dict(prep_res.values or {})
            merged_prep_values["mailing_address"] = resolved.values["mailing_address"]
            prep_res = prep_res.model_copy(update={"values": merged_prep_values})
        if prep_res.status == "input_required":
            return StepOutcome(
                phase="input_required",
                skill=skill,
                agent_name=agent_name,
                agent_url=agent_url,
                specialist_task_id=task_id,
                question=prep_res.question or "Additional information is needed.",
                values=resolved.values,
                result=prep_res,
            )
        if prep_res.status == "refused":
            return await self._handle_prepare_refusal(
                prep_res=prep_res,
                agent_name=agent_name,
                agent_url=agent_url,
                skill=skill,
                task_id=task_id,
                effective_values=resolved.values,
                customer_id=customer_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
        return await self._gate_prepared_step(
            prep_res=prep_res,
            agent_name=agent_name,
            agent_url=agent_url,
            skill=skill,
            task_id=task_id,
            effective_values=resolved.values,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
            planned_actions=planned_actions,
        )

    async def _verify_catalog_before_execute(
        self,
        *,
        agent_name: str,
        skill: str,
        values: dict[str, Any],
        identity_token: str,
        request_id: str,
        conversation_id: str,
        specialist_task_id: str | None,
    ) -> tuple[CatalogEntryModel | None, StepOutcome | None]:
        try:
            cat_entry = await self._lookup_catalog_entry(agent_name)
        except ServiceClientError as exc:
            return None, StepOutcome(
                phase="refused",
                skill=skill,
                agent_name=agent_name,
                specialist_task_id=specialist_task_id,
                code="catalog_unavailable",
                message=f"Catalog check failed before execute: {exc.message}",
            )
        if cat_entry is not None and cat_entry.status == "approved":
            return cat_entry, None

        customer_id = safe_customer_sub(identity_token)
        await self.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="blocked_attempt",
            data=BlockedAttemptEventData(
                reason="agent_not_approved_at_execute",
                agent=agent_name,
                skill=skill,
                catalog_status=cat_entry.status if cat_entry else "missing",
                customer_id=customer_id,
            ),
        )
        if cat_entry is not None and cat_entry.status == "suspended" and customer_id != "unknown":
            handoff = await self.open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag="vendor_unavailable",
                summary=f"Agent {agent_name} suspended before executing {skill}",
                details={"action": skill, "agent": agent_name, "values": values},
            )
            return None, StepOutcome(
                phase="stopped",
                skill=skill,
                agent_name=agent_name,
                specialist_task_id=specialist_task_id,
                code="agent_suspended",
                message=format_policy_stop("vendor_unavailable"),
                handoff=handoff,
            )
        return None, StepOutcome(
            phase="refused",
            skill=skill,
            agent_name=agent_name,
            specialist_task_id=specialist_task_id,
            code="agent_not_approved",
            message=f"Agent {agent_name!r} is not currently approved for execution.",
        )

    async def _handle_execute_failure(
        self,
        *,
        exec_res: ServiceResult,
        agent_name: str,
        skill: str,
        task_id: str,
        identity_token: str,
        request_id: str,
        conversation_id: str,
    ) -> StepOutcome:
        err_msg = "; ".join(exec_res.errors) if exec_res.errors else "Execution failed."
        if exec_res.code in {
            "card_cancel_failed_partial",
            "close_failed_uncompensated",
        } or (exec_res.facts or {}).get("handoff_required"):
            customer_id = safe_customer_sub(identity_token)
            handoff_res = (
                await self.open_policy_stop_handoff(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    customer_id=customer_id,
                    tag="handoff",
                    summary=err_msg,
                    details={"action": skill, "agent": agent_name, "code": exec_res.code},
                )
                if customer_id != "unknown"
                else None
            )
            cust_msg = (
                "We couldn't finish closing your account and could not automatically reverse "
                "the transfer. A banking specialist has been notified to complete this for you."
                if exec_res.code == "close_failed_uncompensated"
                else err_msg
            )
            return StepOutcome(
                phase="stopped",
                skill=skill,
                agent_name=agent_name,
                specialist_task_id=task_id,
                code=exec_res.code,
                message=cust_msg,
                receipt=exec_res.receipt,
                handoff=handoff_res,
                result=exec_res,
            )
        return StepOutcome(
            phase="refused",
            skill=skill,
            agent_name=agent_name,
            specialist_task_id=task_id,
            code=exec_res.code,
            message=err_msg,
            result=exec_res,
        )

    async def execute_step(
        self,
        *,
        agent_name: str,
        agent_url: str,
        skill: str,
        values: dict[str, Any],
        identity_token: str,
        approval_token: str | None,
        request_id: str,
        conversation_id: str,
        specialist_task_id: str | None = None,
    ) -> StepOutcome:
        """Re-check catalog approval status, run `execute` on the specialist, and format receipt."""
        cat_entry, early_err = await self._verify_catalog_before_execute(
            agent_name=agent_name,
            skill=skill,
            values=values,
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
            specialist_task_id=specialist_task_id,
        )
        if early_err is not None or cat_entry is None:
            return early_err or StepOutcome(
                phase="refused", skill=skill, agent_name=agent_name, code="agent_not_approved"
            )

        exec_res, task_id = await self.call_specialist(
            agent_name=agent_name,
            agent_url=agent_url,
            payload=ServicingPayload(mode="execute", skill=skill, values=values),
            identity_token=identity_token,
            approval_token=approval_token,
            request_id=request_id,
            conversation_id=conversation_id,
            task_id=specialist_task_id,
        )
        if exec_res.status == "completed" and exec_res.receipt is not None:
            if cat_entry.kind == "vendor":
                receipt_data = attach_approval_jti_to_receipt(
                    receipt=exec_res.receipt,
                    agent_name=agent_name,
                    skill=skill,
                    values=values,
                    approval_token=approval_token,
                )
                await self.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="receipt",
                    data=ReceiptEventData.model_validate(receipt_data),
                )
            return StepOutcome(
                phase="completed",
                skill=skill,
                agent_name=agent_name,
                specialist_task_id=task_id,
                receipt=exec_res.receipt,
                message=format_receipt_confirmation(exec_res.receipt),
                result=exec_res,
            )
        return await self._handle_execute_failure(
            exec_res=exec_res,
            agent_name=agent_name,
            skill=skill,
            task_id=task_id,
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
        )
