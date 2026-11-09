"""Orchestrator prepare -> policy -> approval -> execute dispatcher (Build Plan §4.2, `ADR-012`)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

import httpx

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.clients import (
    A2AClient,
    ControlPlaneClient,
    CoreClient,
    EgressClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.clients.control_plane import CatalogEntryModel
from bank.common.events import (
    AgentOutboundWrite,
    AuditEventCreate,
    EventActor,
)
from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.ids import (
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.servicing import ServiceResult, ServicingPayload
from bank.orchestrator.templates import (
    format_insufficient_funds_prompt,
    format_policy_stop,
    format_receipt_confirmation,
)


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

    async def _fetch_catalog_versions(self) -> dict[str, Any]:
        rows = await self.cp_client.list_approved_catalog()
        return {
            "agent_cards": {r.name: r.card_sha for r in rows},
            "image_digests": {r.name: r.image_digest for r in rows},
        }

    async def record_event(
        self,
        *,
        request_id: str,
        conversation_id: str,
        event_type: str,
        actor_kind: str = "service",
        actor_id: str = "orchestrator",
        identity_token: str | None = None,
        data: Mapping[str, Any],
    ) -> None:
        versions = await self._fetch_catalog_versions()
        payload = AuditEventCreate(
            request_id=request_id,
            conversation_id=conversation_id,
            type=event_type,
            actor=EventActor(kind=actor_kind, id=actor_id),  # type: ignore[arg-type]
            data=dict(data),
            versions=versions,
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
        for entry in entries:
            if entry.name == agent_name:
                return entry
        return None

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
        parts: list[dict[str, Any]] = [{"data": payload.model_dump(mode="json")}]
        if user_text:
            parts.append({"text": user_text})

        message_obj: dict[str, Any] = {
            "messageId": str(uuid.uuid4()),
            "role": "ROLE_USER",
            "contextId": conversation_id,
            "parts": parts,
        }

        metadata: dict[str, Any] = {
            META_IDENTITY: identity_token,
            META_REQUEST_ID: request_id,
            META_CONVERSATION_ID: conversation_id,
        }
        if approval_token:
            metadata[META_APPROVAL] = approval_token

        rpc_body = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "SendMessage",
            "params": {
                "message": message_obj,
                "metadata": metadata,
            },
        }

        await self.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="agent_called",
            data={
                "agent": agent_name,
                "skill": payload.skill,
                "mode": payload.mode,
            },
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
                body: dict[str, Any] = vendor_env.model_dump(mode="json", exclude_none=True)
            else:
                a2a_env = await self.a2a_client.send_rpc(
                    target_name=agent_name,
                    target_url=agent_url,
                    rpc_body=rpc_body,
                )
                body = a2a_env.model_dump(mode="json", exclude_none=True)
        except ServiceClientError as exc:
            err_res = ServiceResult(
                status="refused",
                code=exc.code or "specialist_http_error",
                errors=[exc.message],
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

        if "error" in body and body["error"] is not None:
            rpc_err = body["error"]
            msg = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
            err_res = ServiceResult(
                status="refused",
                code="specialist_rpc_error",
                errors=[f"Specialist {agent_name!r} RPC error: {msg}"],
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

        raw_res = body.get("result") or {}
        raw_task = raw_res.get("task")
        task_obj: dict[str, Any] = (
            dict(raw_task)
            if isinstance(raw_task, dict)
            else (dict(raw_res) if isinstance(raw_res, dict) else {})
        )
        resolved_task_id = str(task_obj.get("id") or task_id or f"task_{uuid.uuid4().hex[:8]}")

        artifact_dict: dict[str, Any] | None = None
        for art in task_obj.get("artifacts") or []:
            for p in art.get("parts") or []:
                if isinstance(p.get("data"), dict):
                    artifact_dict = dict(p["data"])
                    break
            if artifact_dict is not None:
                break

        if artifact_dict is not None:
            parsed = ServiceResult.model_validate(artifact_dict)
        else:
            parsed = ServiceResult(
                status="refused",
                code="empty_specialist_artifact",
                errors=[f"Specialist {agent_name!r} returned no ServiceResult artifact"],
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
        await self.record_event(
            request_id=request_id,
            conversation_id=conversation_id,
            event_type="agent_result",
            data={
                "agent": agent_name,
                "skill": payload.skill,
                "mode": payload.mode,
                "status": parsed.status,
                "code": parsed.code,
            },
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
    ) -> dict[str, Any]:
        appr_model = await self.cp_client.create_approval(
            request_id=request_id,
            conversation_id=conversation_id,
            customer_id=customer_id,
            specialist=specialist,
            action=action,
            values=values,
            facts=facts,
            identity_token=identity_token,
        )
        appr = appr_model.model_dump(mode="json")
        completed_types = {str(s.get("type")) for s in (appr.get("completed_steps") or [])}
        if "otp" in required_steps and "otp" not in completed_types:
            await self.cp_client.send_otp(appr["approval_id"])
            refreshed = await self.fetch_approval(appr["approval_id"])
            if refreshed is not None:
                appr = refreshed
        return appr

    async def _open_policy_stop_handoff(
        self,
        *,
        request_id: str,
        conversation_id: str,
        customer_id: str,
        tag: str,
        summary: str,
        details: dict[str, Any],
    ) -> dict[str, Any]:
        handoff = await self.cp_client.create_handoff(
            request_id=request_id,
            conversation_id=conversation_id,
            customer_id=customer_id,
            tag=tag,
            summary=summary,
            details=details,
        )
        return handoff.model_dump(mode="json")

    async def fetch_approval(self, approval_id: str) -> dict[str, Any] | None:
        try:
            appr = await self.cp_client.get_approval(approval_id)
            return appr.model_dump(mode="json")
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
    ) -> tuple[dict[str, Any] | None, ServiceResult | None]:
        """Resolve vendor card handles strictly against the customer's own Core card tokens."""
        if not await self._is_vendor_agent(agent_name):
            return dict(values), None

        clean = dict(values)
        raw_card = str(clean.pop("card", "") or clean.get("card_token") or "").strip()
        if not raw_card:
            return None, ServiceResult(
                status="refused",
                code="missing_card_token",
                errors=["Please specify which card on your profile to service."],
            )

        try:
            handles = await self.core_client.get_customer_handles(
                customer_id,
                identity_token=identity_token,
                request_id=request_id,
            )
        except ServiceClientError as exc:
            return None, ServiceResult(
                status="refused",
                code=exc.code or "core_handles_failed",
                errors=["Unable to verify customer card ownership."],
            )

        matched_token: str | None = None
        lower_raw = raw_card.lower()
        for handle, entry in handles.cards_by_handle.items():
            card_id = str(entry.get("card_id") or "")
            last4 = str(entry.get("last4") or "")
            card_type = str(entry.get("card_type") or "")
            candidates = {
                str(handle).lower(),
                card_id.lower(),
                f"card ending {last4}".lower(),
                f"{card_type} card ending {last4}".lower(),
                last4.lower(),
            }
            if lower_raw in candidates and card_id:
                matched_token = card_id
                break

        if matched_token is None:
            await self.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data={
                    "reason": "card_not_owned_by_customer",
                    "skill": skill,
                    "customer_id": customer_id,
                },
            )
            return None, ServiceResult(
                status="refused",
                code="card_not_owned_by_customer",
                errors=["That card is not on your profile."],
            )

        clean["card_token"] = matched_token

        if skill == "replace_card" and not str(clean.get("mailing_address") or "").strip():
            try:
                facts = await self.core_client.get_customer_facts(
                    customer_id,
                    identity_token=identity_token,
                    request_id=request_id,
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
            except ServiceClientError:
                pass

        return clean, None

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
    ) -> dict[str, Any]:
        """Run `prepare`, evaluate policy fail-closed, and pause, stop, or execute."""
        effective_values, vendor_err = await self._resolve_vendor_values(
            agent_name=agent_name,
            skill=skill,
            values=values,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
        )
        if vendor_err is not None or effective_values is None:
            ref = vendor_err or ServiceResult(
                status="refused",
                code="invalid_vendor_values",
                errors=["Invalid card request."],
            )
            return {
                "phase": "refused",
                "skill": skill,
                "agent_name": agent_name,
                "code": ref.code,
                "message": "; ".join(ref.errors) if ref.errors else "Request was refused.",
                "result": ref,
            }

        prep_res, task_id = await self.call_specialist(
            agent_name=agent_name,
            agent_url=agent_url,
            payload=ServicingPayload(mode="prepare", skill=skill, values=effective_values),
            identity_token=identity_token,
            request_id=request_id,
            conversation_id=conversation_id,
            task_id=specialist_task_id,
            user_text=user_text,
        )

        if prep_res.status == "input_required":
            return {
                "phase": "input_required",
                "skill": skill,
                "agent_name": agent_name,
                "agent_url": agent_url,
                "specialist_task_id": task_id,
                "question": prep_res.question or "Additional information is needed.",
                "values": effective_values,
                "result": prep_res,
            }

        if prep_res.status == "refused":
            if prep_res.code in {
                "vendor_suspended",
                "vendor_unavailable",
                "vendor_not_approved",
                "vendor_not_registered",
            }:
                msg = format_policy_stop("vendor_unavailable")
                handoff = await self._open_policy_stop_handoff(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    customer_id=customer_id,
                    tag="vendor_unavailable",
                    summary=f"Vendor {agent_name} unavailable for {skill}",
                    details={
                        "action": skill,
                        "agent": agent_name,
                        "values": effective_values,
                        "code": prep_res.code,
                    },
                )
                return {
                    "phase": "stopped",
                    "skill": skill,
                    "agent_name": agent_name,
                    "message": msg,
                    "handoff": handoff,
                    "result": prep_res,
                }

            if prep_res.code == "insufficient_funds" and prep_res.facts:
                avail = str(prep_res.facts.get("available_balance") or "0.00")
                handle = str(prep_res.facts.get("account_handle") or "your account")
                sugg = (
                    str(prep_res.facts["suggested_amount"])
                    if prep_res.facts.get("suggested_amount")
                    else None
                )
                question = prep_res.question or format_insufficient_funds_prompt(
                    available_balance=avail,
                    account_handle=handle,
                    suggested_amount=sugg,
                )
                return {
                    "phase": "input_required",
                    "code": "insufficient_funds",
                    "skill": skill,
                    "agent_name": agent_name,
                    "agent_url": agent_url,
                    "specialist_task_id": task_id,
                    "question": question,
                    "values": effective_values,
                    "result": prep_res,
                }

            if prep_res.code in {
                "account_not_found_or_closed",
                "payout_account_not_on_file",
                "card_not_found",
            }:
                await self.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="blocked_attempt",
                    actor_kind="service",
                    actor_id="orchestrator",
                    data={
                        "reason": prep_res.code,
                        "agent": agent_name,
                        "skill": skill,
                        "customer_id": customer_id,
                    },
                )

            err_msg = "; ".join(prep_res.errors) if prep_res.errors else "Request was refused."
            return {
                "phase": "refused",
                "skill": skill,
                "agent_name": agent_name,
                "code": prep_res.code,
                "message": err_msg,
                "result": prep_res,
            }

        prepared_values = dict(prep_res.values or effective_values)
        combined_facts = {**prepared_values, **(prep_res.facts or {})}
        try:
            decision_model = await self.cp_client.decide_policy(
                action=skill,
                facts=combined_facts,
                values=prepared_values,
                customer_id=customer_id,
                conversation_id=conversation_id,
                identity_token=identity_token,
                request_id=request_id,
            )
            decision = decision_model.model_dump(mode="json")
        except ServiceClientError as exc:
            try:
                await self._open_policy_stop_handoff(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    customer_id=customer_id,
                    tag="handoff",
                    summary=f"Policy decision service error on {skill}",
                    details={"action": skill, "error": exc.message},
                )
            except ServiceClientError:
                pass
            return {
                "phase": "refused",
                "skill": skill,
                "agent_name": agent_name,
                "code": "policy_unavailable",
                "message": "Unable to verify policy requirements right now. Please try again.",
            }

        if decision.get("stopped"):
            tag = str(decision.get("stop_tag") or "fraud_case")
            reasons = list(decision.get("reasons") or [])
            stop_reason = str(decision.get("stop_reason") or "; ".join(reasons) or tag)
            msg = format_policy_stop(tag, reasons)
            handoff = await self._open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag=tag,
                summary=f"Policy stop on {skill}: {stop_reason}",
                details={
                    "action": skill,
                    "values": prepared_values,
                    "reasons": reasons,
                    "stop_reason": stop_reason,
                },
            )
            return {
                "phase": "stopped",
                "skill": skill,
                "agent_name": agent_name,
                "message": msg,
                "handoff": handoff,
                "decision": decision,
            }

        req_steps = list(decision.get("required_steps") or [])
        if not req_steps:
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
            required_steps=req_steps,
            identity_token=identity_token,
        )
        approval_card = {
            "approval_id": approval["approval_id"],
            "request_id": request_id,
            "specialist": agent_name,
            "action": skill,
            "values": prepared_values,
            "values_hash": approval["values_hash"],
            "required_steps": approval["required_steps"],
            "completed_steps": approval.get("completed_steps") or [],
            "reasons": approval.get("reasons") or [],
            "disclosure": approval.get("disclosure"),
            "callback_required": bool(approval.get("callback_required", False)),
            "display": prep_res.display or prepared_values,
            "facts": prep_res.facts or {},
        }
        return {
            "phase": "awaiting_approval",
            "skill": skill,
            "agent_name": agent_name,
            "agent_url": agent_url,
            "specialist_task_id": task_id,
            "prepared_values": prepared_values,
            "approval": approval,
            "approval_card": approval_card,
            "message": f"Please review and approve {skill.replace('_', ' ')}.",
        }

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
    ) -> dict[str, Any]:
        """Re-check catalog approval status, run `execute` on the specialist, and format receipt."""
        try:
            cat_entry = await self._lookup_catalog_entry(agent_name)
        except ServiceClientError as exc:
            return {
                "phase": "refused",
                "skill": skill,
                "agent_name": agent_name,
                "specialist_task_id": specialist_task_id,
                "code": "catalog_unavailable",
                "message": f"Catalog check failed before execute: {exc.message}",
            }

        if cat_entry is None or cat_entry.status != "approved":
            customer_id = "unknown"
            try:
                customer_id = verify_identity_token(identity_token).sub
            except IdentityTokenError:
                customer_id = "unknown"
            await self.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type="blocked_attempt",
                data={
                    "reason": "agent_not_approved_at_execute",
                    "agent": agent_name,
                    "skill": skill,
                    "catalog_status": cat_entry.status if cat_entry else "missing",
                    "customer_id": customer_id,
                },
            )
            if (
                cat_entry is not None
                and cat_entry.status == "suspended"
                and customer_id != "unknown"
            ):
                msg = format_policy_stop("vendor_unavailable")
                handoff = await self._open_policy_stop_handoff(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    customer_id=customer_id,
                    tag="vendor_unavailable",
                    summary=f"Agent {agent_name} suspended before executing {skill}",
                    details={"action": skill, "agent": agent_name, "values": values},
                )
                return {
                    "phase": "stopped",
                    "skill": skill,
                    "agent_name": agent_name,
                    "specialist_task_id": specialist_task_id,
                    "code": "agent_suspended",
                    "message": msg,
                    "handoff": handoff,
                }
            return {
                "phase": "refused",
                "skill": skill,
                "agent_name": agent_name,
                "specialist_task_id": specialist_task_id,
                "code": "agent_not_approved",
                "message": f"Agent {agent_name!r} is not currently approved for execution.",
            }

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
                receipt_data = dict(exec_res.receipt)
                if approval_token and not receipt_data.get("approval_jti"):
                    try:
                        appr_claims = verify_approval_token(
                            approval_token,
                            expected_aud=agent_name,
                            expected_act=skill,
                            expected_values=values,
                        )
                        receipt_data["approval_jti"] = appr_claims.jti
                    except ApprovalTokenError:
                        pass
                await self.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="receipt",
                    actor_kind="service",
                    actor_id="orchestrator",
                    data=receipt_data,
                )
            msg = format_receipt_confirmation(exec_res.receipt)
            return {
                "phase": "completed",
                "skill": skill,
                "agent_name": agent_name,
                "specialist_task_id": task_id,
                "receipt": exec_res.receipt,
                "message": msg,
                "result": exec_res,
            }

        err_msg = "; ".join(exec_res.errors) if exec_res.errors else "Execution failed."
        if exec_res.code == "card_cancel_failed_partial" or (exec_res.facts or {}).get(
            "handoff_required"
        ):
            customer_id = "unknown"
            try:
                customer_id = verify_identity_token(identity_token).sub
            except IdentityTokenError:
                customer_id = "unknown"
            handoff_res: dict[str, Any] | None = None
            if customer_id != "unknown":
                handoff_res = await self._open_policy_stop_handoff(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    customer_id=customer_id,
                    tag="partial_execution_failure",
                    summary=err_msg,
                    details={
                        "action": skill,
                        "agent": agent_name,
                        "values": values,
                        "code": exec_res.code,
                        "facts": exec_res.facts or {},
                    },
                )
            return {
                "phase": "stopped",
                "skill": skill,
                "agent_name": agent_name,
                "specialist_task_id": task_id,
                "code": exec_res.code,
                "message": err_msg,
                "receipt": exec_res.receipt,
                "handoff": handoff_res,
                "result": exec_res,
            }
        return {
            "phase": "refused",
            "skill": skill,
            "agent_name": agent_name,
            "specialist_task_id": task_id,
            "code": exec_res.code,
            "message": err_msg,
            "result": exec_res,
        }
