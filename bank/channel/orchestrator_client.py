"""Async A2A v1.0 client from Channel (`:8300`) to Orchestrator (`:8100`, `ADR-012`)."""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx

from bank.common.clients import A2AClient, ServiceClientError
from bank.common.ids import (
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)

DEFAULT_ORCHESTRATOR_URL = "http://localhost:8100"


class OrchestratorClient:
    """Sends A2A v1.0 `SendMessage` requests to the Orchestrator via pooled `A2AClient`."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        orchestrator_url: str | None = None,
    ) -> None:
        self.orchestrator_url: str = (
            orchestrator_url or os.getenv("FS_ORCHESTRATOR_URL") or DEFAULT_ORCHESTRATOR_URL
        )
        named = {"orchestrator": http_client} if http_client is not None else None
        self._a2a = A2AClient(named_clients=named, caller_service="channel", timeout=60.0)

    async def aclose(self) -> None:
        await self._a2a.aclose()

    async def send_message(
        self,
        *,
        conversation_id: str,
        identity_token: str,
        request_id: str,
        text: str | None = None,
        data: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        if data is not None:
            parts.append({"data": data})
        if text:
            parts.append({"text": text})
        if not parts:
            parts.append({"text": ""})

        msg_obj: dict[str, Any] = {
            "messageId": str(uuid.uuid4()),
            "role": "ROLE_USER",
            "contextId": conversation_id,
            "parts": parts,
        }

        rpc_body = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "SendMessage",
            "params": {
                "message": msg_obj,
                "metadata": {
                    META_IDENTITY: identity_token,
                    META_REQUEST_ID: request_id,
                    META_CONVERSATION_ID: conversation_id,
                },
            },
        }

        try:
            env = await self._a2a.send_rpc(
                target_name="orchestrator",
                target_url=self.orchestrator_url,
                rpc_body=rpc_body,
            )
        except ServiceClientError as exc:
            return {
                "task_id": task_id or conversation_id,
                "status": "failed",
                "code": exc.code,
                "response": exc.message,
                "approval_card": None,
            }

        raw_res = env.result or {}
        raw_task = raw_res.get("task")
        task_obj: dict[str, Any] = (
            dict(raw_task)
            if isinstance(raw_task, dict)
            else (dict(raw_res) if isinstance(raw_res, dict) else {})
        )
        resolved_task_id = str(task_obj.get("id") or task_id or conversation_id)

        artifact_data: dict[str, Any] = {}
        for art in task_obj.get("artifacts") or []:
            for p in art.get("parts") or []:
                if isinstance(p.get("data"), dict):
                    artifact_data = dict(p["data"])
                    break
            if artifact_data:
                break

        if not artifact_data:
            return {
                "task_id": resolved_task_id,
                "status": "failed",
                "code": "missing_orchestrator_artifact",
                "response": "Orchestrator returned no servicing artifact.",
                "question": None,
                "approval_card": None,
                "approval_form": None,
                "receipts": [],
                "handoff": None,
            }

        return {
            "task_id": resolved_task_id,
            "status": str(artifact_data.get("status") or "completed"),
            "code": artifact_data.get("code"),
            "response": str(artifact_data.get("response") or ""),
            "question": artifact_data.get("question"),
            "approval_card": artifact_data.get("approval_card"),
            "approval_form": artifact_data.get("approval_form"),
            "receipts": list(artifact_data.get("receipts") or []),
            "handoff": artifact_data.get("handoff"),
        }
