"""Async A2A v1.0 client from Channel (`:8300`) to Orchestrator (`:8100`, Build Plan §3.6)."""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx

from bank.common.ids import (
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)

DEFAULT_ORCHESTRATOR_URL = "http://localhost:8100"


class OrchestratorClient:
    """Sends A2A v1.0 `SendMessage` requests to the Orchestrator with identity metadata."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        orchestrator_url: str | None = None,
    ) -> None:
        self.http_client = http_client
        self.orchestrator_url: str = (
            orchestrator_url
            or os.getenv("FS_ORCHESTRATOR_URL")
            or DEFAULT_ORCHESTRATOR_URL
        )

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

        if self.http_client is not None:
            resp = await self.http_client.post(
                "/", json=rpc_body, headers={"A2A-Version": "1.0"}
            )
        else:
            async with httpx.AsyncClient(base_url=self.orchestrator_url, timeout=30.0) as client:
                resp = await client.post(
                    "/", json=rpc_body, headers={"A2A-Version": "1.0"}
                )

        if resp.status_code != 200:
            return {
                "task_id": task_id or conversation_id,
                "status": "failed",
                "response": f"Orchestrator returned HTTP {resp.status_code}",
                "approval_card": None,
            }

        body = resp.json()
        raw_res = body.get("result") or {}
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
