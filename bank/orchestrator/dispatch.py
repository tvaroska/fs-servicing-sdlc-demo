"""Orchestrator prepare -> policy -> approval -> execute dispatcher (Build Plan §4.2, `ADR-012`)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from bank.common.approval import verify_approval_token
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
from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.ids import META_APPROVAL, META_CONVERSATION_ID, META_IDENTITY, META_REQUEST_ID
from bank.common.servicing import ServiceResult, ServicingPayload
from bank.orchestrator.models import (
    A2aRpcEnvelope,
    ApprovalCardView,
    CatalogVersionStamps,
    StepOutcome,
    VendorResolution,
)
from bank.orchestrator.templates import (
    format_insufficient_funds_prompt,
    format_policy_stop,
    format_receipt_confirmation,
)

ActorKind = Literal["service", "customer", "staff"]


def _build_a2a_rpc_body(
    *,
    payload: ServicingPayload,
    conversation_id: str,
    identity_token: str,
    request_id: str,
    approval_token: str | None = None,
    user_text: str | None = None,
) -> A2aRpcEnvelope:
    parts: list[dict[str, Any]] = [{"data": payload.model_dump(mode="json")}]
    if user_text:
        parts.append({"text": user_text})
    metadata: dict[str, str] = {
        META_IDENTITY: identity_token,
        META_REQUEST_ID: request_id,
        META_CONVERSATION_ID: conversation_id,
    }
    if approval_token:
        metadata[META_APPROVAL] = approval_token
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "contextId": conversation_id,
                "parts": parts,
            },
            "metadata": metadata,
        },
    }


def _extract_specialist_result(
    body: Mapping[str, Any],
    *,
    agent_name: str,
    fallback_task_id: str | None,
) -> tuple[ServiceResult, str]:
    if "error" in body and body["error"] is not None:
        rpc_err = body["error"]
        msg = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
        err = ServiceResult(
            status="refused",
            code="specialist_rpc_error",
            errors=[f"Specialist {agent_name!r} RPC error: {msg}"],
        )
        return err, fallback_task_id or "task_error"

    raw_res = body.get("result") or {}
    raw_task = raw_res.get("task") if isinstance(raw_res, Mapping) else None
    task_obj: dict[str, Any] = (
        dict(raw_task)
        if isinstance(raw_task, Mapping)
        else (dict(raw_res) if isinstance(raw_res, Mapping) else {})
    )
    resolved_task_id = str(task_obj.get("id") or fallback_task_id or f"task_{uuid.uuid4().hex[:8]}")

    for art in task_obj.get("artifacts") or []:
        for p in art.get("parts") or []:
            if isinstance(p.get("data"), dict):
                return ServiceResult.model_validate(dict(p["data"])), resolved_task_id

    missing = ServiceResult(
        status="refused",
        code="empty_specialist_artifact",
        errors=[f"Specialist {agent_name!r} returned no ServiceResult artifact"],
    )
    return missing, resolved_task_id


def _safe_customer_sub(identity_token: str) -> str:
    try:
        return verify_identity_token(identity_token).sub
    except IdentityTokenError:
        return "unknown"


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
        self.a2a_client = A2AClient(named_clients=specialist_clients)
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
        rpc_body = _build_a2a_rpc_body(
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

        parsed, resolved_task_id = _extract_specialist_result(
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
    ) -> ApprovalRecordModel:
        appr = await self.cp_client.create_approval(
            request_id=request_id,
            conversation_id=conversation_id,
            customer_id=customer_id,
            specialist=specialist,
            action=action,
            values=values,
            facts=facts,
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
        """Resolve vendor card handles strictly against the customer's own Core card tokens."""
        if not await self._is_vendor_agent(agent_name):
            return VendorResolution(values=dict(values))

        clean = dict(values)
        raw_card = str(clean.pop("card", "") or clean.get("card_token") or "").strip()
        if not raw_card:
            return VendorResolution(
                error=ServiceResult(
                    status="refused",
                    code="missing_card_token",
                    errors=["Please specify which card on your profile to service."],
                )
            )
        try:
            handles = await self.core_client.get_customer_handles(
                customer_id, identity_token=identity_token, request_id=request_id
            )
        except ServiceClientError as exc:
            return VendorResolution(
                error=ServiceResult(
                    status="refused",
                    code=exc.code or "core_handles_failed",
                    errors=["Unable to verify customer card ownership."],
                )
            )

        lower_raw = raw_card.lower()
        matched = next(
            (
                str(entry["card_id"])
                for handle, entry in handles.cards_by_handle.items()
                if entry.get("card_id")
                and lower_raw
                in {
                    str(handle).lower(),
                    str(entry["card_id"]).lower(),
                    f"card ending {entry.get('last4', '')}".lower(),
                    f"{entry.get('card_type', '')} card ending {entry.get('last4', '')}".lower(),
                    str(entry.get("last4") or "").lower(),
                }
            ),
            None,
        )
        if matched is None:
            await self.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data=BlockedAttemptEventData(
                    reason="card_not_owned_by_customer", skill=skill, customer_id=customer_id
                ),
            )
            return VendorResolution(
                error=ServiceResult(
                    status="refused",
                    code="card_not_owned_by_customer",
                    errors=["That card is not on your profile."],
                )
            )

        clean["card_token"] = matched
        if skill == "replace_card" and not str(clean.get("mailing_address") or "").strip():
            facts = await self.core_client.get_customer_facts(
                customer_id, identity_token=identity_token, request_id=request_id
            )
            addrs = list(facts.addresses)
            chosen = next(
                (a for a in addrs if a.get("type") == "mailing"),
                next((a for a in addrs if a.get("type") == "primary"), None),
            )
            if chosen:
                clean["mailing_address"] = (
                    f"{chosen.get('street', '')}, {chosen.get('city', '')}, "
                    f"{chosen.get('state', '')} {chosen.get('zip_code', '')}"
                ).strip(", ")
        return VendorResolution(values=clean)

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
        if prep_res.code in {
            "vendor_suspended",
            "vendor_unavailable",
            "vendor_not_approved",
            "vendor_not_registered",
        }:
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
            facts = prep_res.facts
            avail = str(facts.get("available_balance") or "0.00")
            handle = str(facts.get("account_handle") or "your account")
            sugg = str(facts["suggested_amount"]) if facts.get("suggested_amount") else None
            question = prep_res.question or format_insufficient_funds_prompt(
                available_balance=avail, account_handle=handle, suggested_amount=sugg
            )
            return StepOutcome(
                phase="input_required",
                code="insufficient_funds",
                skill=skill,
                agent_name=agent_name,
                agent_url=agent_url,
                specialist_task_id=task_id,
                question=question,
                values=effective_values,
                result=prep_res,
            )

        if prep_res.code in {
            "account_not_found_or_closed",
            "payout_account_not_on_file",
            "card_not_found",
        }:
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
        )
        card = ApprovalCardView(
            approval_id=approval.approval_id,
            request_id=request_id,
            specialist=agent_name,
            action=skill,
            values=prepared_values,
            values_hash=approval.values_hash,
            required_steps=approval.required_steps,
            completed_steps=approval.completed_steps,
            reasons=approval.reasons,
            disclosure=approval.disclosure,
            callback_required=approval.callback_required,
            display=prep_res.display or prepared_values,
            facts=prep_res.facts or {},
        )
        return StepOutcome(
            phase="awaiting_approval",
            skill=skill,
            agent_name=agent_name,
            agent_url=agent_url,
            specialist_task_id=task_id,
            prepared_values=prepared_values,
            approval=approval,
            approval_card=card,
            message=f"Please review and approve {skill.replace('_', ' ')}.",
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

        prep_res, task_id = await self.call_specialist(
            agent_name=agent_name,
            agent_url=agent_url,
            payload=ServicingPayload(mode="prepare", skill=skill, values=resolved.values),
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
            task_id=specialist_task_id,
            user_text=user_text,
        )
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

        customer_id = _safe_customer_sub(identity_token)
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
            msg = format_policy_stop("vendor_unavailable")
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
                message=msg,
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

    async def _record_vendor_receipt(
        self,
        *,
        receipt: Mapping[str, Any],
        agent_name: str,
        skill: str,
        values: dict[str, Any],
        approval_token: str | None,
        request_id: str,
        conversation_id: str,
    ) -> None:
        receipt_data = dict(receipt)
        if approval_token and not receipt_data.get("approval_jti"):
            appr_claims = verify_approval_token(
                approval_token,
                expected_aud=agent_name,
                expected_act=skill,
                expected_values=values,
            )
            receipt_data["approval_jti"] = appr_claims.jti
        await self.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="receipt",
            data=ReceiptEventData.model_validate(receipt_data),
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
        if exec_res.code == "card_cancel_failed_partial" or (exec_res.facts or {}).get(
            "handoff_required"
        ):
            customer_id = _safe_customer_sub(identity_token)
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
            return StepOutcome(
                phase="stopped",
                skill=skill,
                agent_name=agent_name,
                specialist_task_id=task_id,
                code=exec_res.code,
                message=err_msg,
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
                await self._record_vendor_receipt(
                    receipt=exec_res.receipt,
                    agent_name=agent_name,
                    skill=skill,
                    values=values,
                    approval_token=approval_token,
                    request_id=request_id,
                    conversation_id=conversation_id,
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
