"""Orchestrator prepare -> policy -> approval -> execute dispatcher (Build Plan §4.2)."""

from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from typing import Any

import httpx

from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    HEADER_SERVICE_KEY,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.keys import load_agent_keys, load_egress_keys, load_service_keys
from bank.common.servicing import ServiceResult, ServicingPayload
from bank.control_plane.approvals import create_approval, get_approval
from bank.control_plane.otp import send_otp_for_approval
from bank.control_plane.policy import decide_and_record
from bank.control_plane.queue import open_handoff
from bank.control_plane.store import ControlPlaneStore
from bank.core.handles import resolve_customer_card
from bank.core.store import CoreStore
from bank.orchestrator.templates import (
    format_insufficient_funds_prompt,
    format_policy_stop,
    format_receipt_confirmation,
)
from bank.records.store import AuditEventCreate, EventActor, RecordsStore

DEFAULT_CONTROL_PLANE_URL = "http://localhost:8000"
DEFAULT_RECORDS_URL = "http://localhost:8010"
DEFAULT_CORE_URL = "http://localhost:8020"
DEFAULT_EGRESS_URL = "http://localhost:8030"


class SpecialistDispatcher:
    """Dispatches `prepare` and `execute` A2A calls to specialists and coordinates approvals."""

    def __init__(
        self,
        *,
        control_plane_store: ControlPlaneStore | None = None,
        control_plane_client: httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        core_store: CoreStore | None = None,
        core_client: httpx.AsyncClient | None = None,
        core_url: str | None = None,
        records_store: RecordsStore | None = None,
        records_client: httpx.AsyncClient | None = None,
        records_url: str | None = None,
        egress_client: httpx.AsyncClient | None = None,
        egress_url: str | None = None,
        specialist_clients: Mapping[str, httpx.AsyncClient] | None = None,
    ) -> None:
        self.control_plane_store = control_plane_store
        self.control_plane_client = control_plane_client
        self.control_plane_url = control_plane_url
        self.core_store = core_store
        self.core_client = core_client
        self.core_url = core_url
        self.records_store = records_store
        self.records_client = records_client
        self.records_url = records_url
        self.egress_client = egress_client
        self.egress_url = egress_url
        self.specialist_clients: dict[str, httpx.AsyncClient] = dict(specialist_clients or {})

    async def _fetch_catalog_versions(self) -> dict[str, Any]:
        if self.control_plane_store is not None:
            return await self.control_plane_store.get_catalog_version_stamps()
        rows: list[dict[str, Any]] = []
        try:
            if self.control_plane_client is not None:
                resp = await self.control_plane_client.get("/catalog/approved")
                if resp.status_code == 200:
                    rows = list(resp.json().get("agents") or [])
            else:
                base: str = (
                    self.control_plane_url
                    or os.getenv("FS_CONTROL_PLANE_URL")
                    or DEFAULT_CONTROL_PLANE_URL
                )
                async with httpx.AsyncClient(base_url=base, timeout=3.0) as client:
                    resp = await client.get("/catalog/approved")
                    if resp.status_code == 200:
                        rows = list(resp.json().get("agents") or [])
        except httpx.HTTPError:
            rows = []
        return {
            "agent_cards": {str(r["name"]): str(r["card_sha"]) for r in rows if "name" in r},
            "image_digests": {str(r["name"]): str(r["image_digest"]) for r in rows if "name" in r},
        }

    async def record_event(
        self,
        *,
        request_id: str,
        conversation_id: str,
        event_type: str,
        actor_kind: str = "service",
        actor_id: str = "orchestrator",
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
        if self.records_store is not None:
            await self.records_store.append_event(payload)
            return
        if self.control_plane_store is not None:
            await self.control_plane_store.record_event(
                request_id=request_id,
                conversation_id=conversation_id,
                event_type=event_type,
                actor_kind=actor_kind,
                actor_id=actor_id,
                data=data,
            )
            return
        svc_key = load_service_keys()["orchestrator"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        body = payload.model_dump(mode="json")
        if self.records_client is not None:
            await self.records_client.post("/events", json=body, headers=headers)
        else:
            base: str = self.records_url or os.getenv("FS_RECORDS_URL") or DEFAULT_RECORDS_URL
            async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                await client.post("/events", json=body, headers=headers)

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
        entry = {
            "request_id": request_id,
            "conversation_id": conversation_id,
            "agent": agent,
            "task_id": task_id,
            "mode": mode,
            "skill": skill,
            "status": status,
        }
        if self.records_store is not None:
            await self.records_store.log_agent_outbound(entry)
            return
        svc_key = load_service_keys()["orchestrator"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        if self.records_client is not None:
            await self.records_client.post("/agent-outbound", json=entry, headers=headers)
        else:
            base: str = self.records_url or os.getenv("FS_RECORDS_URL") or DEFAULT_RECORDS_URL
            async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                await client.post("/agent-outbound", json=entry, headers=headers)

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
        egress_url = self.egress_url or os.getenv("FS_EGRESS_URL")
        client = self.specialist_clients.get(agent_name)
        try:
            if is_vendor and (self.egress_client is not None or egress_url):
                egress_headers = {
                    HEADER_EGRESS_KEY: load_egress_keys()["orchestrator"],
                    HEADER_REQUEST_ID: request_id,
                    HEADER_CONVERSATION_ID: conversation_id,
                    "A2A-Version": "1.0",
                }
                if self.egress_client is not None:
                    resp = await self.egress_client.post(
                        f"/vendor/{agent_name}/a2a",
                        json=rpc_body,
                        headers=egress_headers,
                    )
                else:
                    async with httpx.AsyncClient(
                        base_url=egress_url or DEFAULT_EGRESS_URL, timeout=15.0
                    ) as eg_http:
                        resp = await eg_http.post(
                            f"/vendor/{agent_name}/a2a",
                            json=rpc_body,
                            headers=egress_headers,
                        )
            elif client is not None:
                resp = await client.post("/", json=rpc_body, headers={"A2A-Version": "1.0"})
            else:
                async with httpx.AsyncClient(base_url=agent_url, timeout=15.0) as http_client:
                    resp = await http_client.post(
                        "/", json=rpc_body, headers={"A2A-Version": "1.0"}
                    )
        except httpx.HTTPError as exc:
            err_res = ServiceResult(
                status="refused",
                code="specialist_unreachable",
                errors=[f"Specialist {agent_name!r} failed: {exc}"],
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

        if resp.status_code != 200:
            err_code = "specialist_http_error"
            err_msg = f"Specialist {agent_name!r} returned HTTP {resp.status_code}"
            try:
                err_json = resp.json()
                if isinstance(err_json, dict):
                    err_code = str(err_json.get("code") or err_code)
                    err_msg = str(err_json.get("message") or err_json.get("detail") or err_msg)
            except ValueError:
                err_code = "specialist_http_error"
            err_res = ServiceResult(
                status="refused",
                code=err_code,
                errors=[err_msg],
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

        body = resp.json()
        if "error" in body:
            rpc_err = body["error"]
            msg = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
            err_res = ServiceResult(
                status="refused",
                code="specialist_rpc_error",
                errors=[f"Specialist {agent_name!r} RPC error: {msg}"],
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

    async def _decide_policy(
        self,
        *,
        action: str,
        facts: dict[str, Any],
        customer_id: str,
        request_id: str,
        conversation_id: str,
    ) -> dict[str, Any]:
        if self.control_plane_store is not None:
            dec = await decide_and_record(
                self.control_plane_store,
                action=action,
                facts=facts,
                customer_id=customer_id,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            return dec.model_dump(mode="json")

        svc_key = load_service_keys()["orchestrator"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        payload = {
            "action": action,
            "facts": facts,
            "customer_id": customer_id,
            "request_id": request_id,
            "conversation_id": conversation_id,
        }
        if self.control_plane_client is not None:
            resp = await self.control_plane_client.post(
                "/policy/decide", json=payload, headers=headers
            )
            return resp.json()
        base: str = (
            self.control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            resp = await client.post("/policy/decide", json=payload, headers=headers)
            return resp.json()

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
        decision: dict[str, Any],
    ) -> dict[str, Any]:
        req_steps = list(decision.get("required_steps") or [])

        if self.control_plane_store is not None:
            appr = await create_approval(
                self.control_plane_store,
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                specialist=specialist,
                action=action,
                values=values,
                facts=facts,
            )
            completed_types = {str(s.get("type")) for s in (appr.get("completed_steps") or [])}
            if "otp" in req_steps and "otp" not in completed_types:
                await send_otp_for_approval(self.control_plane_store, str(appr["approval_id"]))
                refreshed = await get_approval(self.control_plane_store, str(appr["approval_id"]))
                if refreshed is not None:
                    appr = refreshed
            return appr

        svc_key = load_service_keys()["orchestrator"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        body = {
            "request_id": request_id,
            "conversation_id": conversation_id,
            "customer_id": customer_id,
            "specialist": specialist,
            "action": action,
            "values": values,
            "facts": facts,
        }
        if self.control_plane_client is not None:
            resp = await self.control_plane_client.post("/approvals", json=body, headers=headers)
            appr = resp.json()
            completed_types = {str(s.get("type")) for s in (appr.get("completed_steps") or [])}
            if "otp" in req_steps and "otp" not in completed_types:
                await self.control_plane_client.post(
                    f"/approvals/{appr['approval_id']}/otp/send",
                    json={},
                    headers=headers,
                )
            return appr

        base: str = (
            self.control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            resp = await client.post("/approvals", json=body, headers=headers)
            appr = resp.json()
            completed_types = {str(s.get("type")) for s in (appr.get("completed_steps") or [])}
            if "otp" in req_steps and "otp" not in completed_types:
                await client.post(
                    f"/approvals/{appr['approval_id']}/otp/send",
                    json={},
                    headers=headers,
                )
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
        if self.control_plane_store is not None:
            return await open_handoff(
                self.control_plane_store,
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag=tag,
                summary=summary,
                details=details,
            )
        svc_key = load_service_keys()["orchestrator"]
        headers = {HEADER_SERVICE_KEY: svc_key}
        body = {
            "request_id": request_id,
            "conversation_id": conversation_id,
            "customer_id": customer_id,
            "tag": tag,
            "summary": summary,
            "details": details,
        }
        if self.control_plane_client is not None:
            resp = await self.control_plane_client.post("/handoffs", json=body, headers=headers)
            return resp.json()
        base: str = (
            self.control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            resp = await client.post("/handoffs", json=body, headers=headers)
            return resp.json()

    async def fetch_approval(self, approval_id: str) -> dict[str, Any] | None:
        if self.control_plane_store is not None:
            return await get_approval(self.control_plane_store, approval_id)
        if self.control_plane_client is not None:
            resp = await self.control_plane_client.get(f"/approvals/{approval_id}")
            return resp.json() if resp.status_code == 200 else None
        base: str = (
            self.control_plane_url
            or os.getenv("FS_CONTROL_PLANE_URL")
            or DEFAULT_CONTROL_PLANE_URL
        )
        async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
            resp = await client.get(f"/approvals/{approval_id}")
            return resp.json() if resp.status_code == 200 else None

    async def _is_vendor_agent(self, agent_name: str) -> bool:
        if agent_name == "card_services":
            return True
        if self.control_plane_store is not None:
            row = await self.control_plane_store.backend.select_one(
                "catalog", where={"name": agent_name}
            )
            return bool(row and row.get("kind") == "vendor")
        return False

    async def _resolve_vendor_values(
        self,
        *,
        agent_name: str,
        values: dict[str, Any],
        customer_id: str,
        identity_token: str,
        request_id: str,
    ) -> dict[str, Any]:
        if agent_name != "card_services":
            return dict(values)

        clean = dict(values)
        raw_card = str(clean.pop("card", "") or clean.get("card_token") or "").strip()
        if not raw_card:
            return clean

        resolved_token = raw_card
        if self.core_store is not None:
            card_row = await resolve_customer_card(self.core_store, customer_id, raw_card)
            if card_row is not None:
                resolved_token = str(card_row["card_id"])
        else:
            agent_key = str(load_agent_keys()["orchestrator"]["key"])
            headers = {
                HEADER_AGENT_KEY: agent_key,
                HEADER_IDENTITY: identity_token,
                HEADER_REQUEST_ID: request_id,
            }
            base: str = self.core_url or os.getenv("FS_CORE_URL") or DEFAULT_CORE_URL
            try:
                if self.core_client is not None:
                    resp = await self.core_client.get(
                        f"/customers/{customer_id}/handles", headers=headers
                    )
                else:
                    async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                        resp = await client.get(
                            f"/customers/{customer_id}/handles", headers=headers
                        )
                if resp.status_code == 200:
                    cards_by_handle = resp.json().get("cards_by_handle") or {}
                    for h, entry in cards_by_handle.items():
                        if raw_card.lower() in {
                            str(h).lower(),
                            str(entry.get("card_id", "")).lower(),
                            f"card ending {entry.get('last4', '')}".lower(),
                            str(entry.get("last4", "")).lower(),
                        }:
                            resolved_token = str(entry["card_id"])
                            break
            except httpx.HTTPError:
                pass

        clean["card_token"] = resolved_token
        return clean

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
        """Run `prepare`, evaluate policy, and either pause for input/approval, stop, or execute."""
        effective_values = await self._resolve_vendor_values(
            agent_name=agent_name,
            values=values,
            customer_id=customer_id,
            identity_token=identity_token,
            request_id=request_id,
        )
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
                    actor_id=agent_name,
                    data={
                        "reason": prep_res.code,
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
        decision = await self._decide_policy(
            action=skill,
            facts=combined_facts,
            customer_id=customer_id,
            request_id=request_id,
            conversation_id=conversation_id,
        )

        if decision.get("stopped") or decision.get("outcome") == "stop":
            tag = str(decision.get("stop_tag") or decision.get("handoff") or "fraud_case")
            reasons = list(decision.get("reasons") or [])
            msg = format_policy_stop(tag, reasons)
            handoff = await self._open_policy_stop_handoff(
                request_id=request_id,
                conversation_id=conversation_id,
                customer_id=customer_id,
                tag=tag,
                summary=f"Policy stop on {skill}: {'; '.join(reasons)}",
                details={"action": skill, "values": prepared_values, "reasons": reasons},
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
            decision=decision,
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
        """Run `execute` on the specialist and format the deterministic confirmation receipt."""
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
            if await self._is_vendor_agent(agent_name):
                await self.record_event(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    event_type="receipt",
                    actor_kind="service",
                    actor_id="egress",
                    data=dict(exec_res.receipt),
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
        return {
            "phase": "refused",
            "skill": skill,
            "agent_name": agent_name,
            "specialist_task_id": task_id,
            "code": exec_res.code,
            "message": err_msg,
            "result": exec_res,
        }
