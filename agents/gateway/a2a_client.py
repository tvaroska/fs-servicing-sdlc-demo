"""A2A v1.0 client for sending tasks from the Channel Gateway to the Command Agent."""

import logging
import os
import uuid
from typing import Any

import httpx

logger = logging.getLogger(__name__)

COMMAND_AGENT_URL = os.environ.get("COMMAND_AGENT_URL", "http://localhost:8100")


def _normalize_task_state(raw_state: str) -> str:
    state = (raw_state or "").strip()
    if state.startswith("TASK_STATE_"):
        return state.removeprefix("TASK_STATE_").lower()
    return state.lower()


class A2AClient:
    """Sends A2A v1.0 SendMessage JSON-RPC requests to the command agent."""

    def __init__(self, base_url: str = COMMAND_AGENT_URL) -> None:
        self._base_url = base_url

    async def send_message(
        self,
        customer_id: str,
        text: str,
        http_client: httpx.AsyncClient,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a text message to the command agent via A2A."""
        payload = {"customer_id": customer_id, "text": text}
        return await self._send_a2a(payload, http_client, task_id, customer_id)

    async def send_form(
        self,
        customer_id: str,
        workflow_type: str,
        form_data: dict[str, Any],
        http_client: httpx.AsyncClient,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a structured form submission to the command agent via A2A."""
        payload = {
            "customer_id": customer_id,
            "input_mode": "form",
            "workflow_type": workflow_type,
            "form_data": form_data,
        }
        return await self._send_a2a(payload, http_client, task_id, customer_id)

    async def _send_a2a(
        self,
        payload: dict[str, Any],
        http_client: httpx.AsyncClient,
        task_id: str | None,
        context_id: str,
    ) -> dict[str, Any]:
        """Send an A2A v1.0 SendMessage JSON-RPC request."""
        effective_payload = {**payload, "session_id": task_id} if task_id else dict(payload)
        message: dict[str, Any] = {
            "messageId": str(uuid.uuid4()),
            "role": "ROLE_USER",
            "parts": [{"data": effective_payload}],
        }
        if context_id:
            message["contextId"] = context_id

        body = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "SendMessage",
            "params": {"message": message},
        }

        resp = await http_client.post(
            self._base_url,
            json=body,
            headers={"A2A-Version": "1.0"},
            timeout=35,
        )
        resp.raise_for_status()
        return self._parse_response(resp.json())

    @staticmethod
    def _parse_response(rpc_response: dict[str, Any]) -> dict[str, Any]:
        """Parse an A2A v1.0 (or v0.3) JSON-RPC response into a flat gateway dict."""
        raw_result = rpc_response.get("result", {})
        task_obj = (
            raw_result.get("task")
            if isinstance(raw_result.get("task"), dict)
            else raw_result
        )

        status = task_obj.get("status", {})
        task_state = _normalize_task_state(status.get("state", ""))

        response_data: dict[str, Any] = {}
        for artifact in task_obj.get("artifacts", []):
            for part in artifact.get("parts", []):
                data = part.get("data")
                if isinstance(data, dict) and data:
                    response_data = data
                    break
            if response_data:
                break

        a2a_task_id = str(response_data.get("session_id") or task_obj.get("id", ""))

        parsed: dict[str, Any] = {
            "response": response_data.get("response", ""),
            "status": response_data.get("status", task_state or "completed"),
            "task_id": a2a_task_id,
            "task_state": task_state,
        }

        approval_form = response_data.get("approval_form")
        if approval_form:
            parsed["approval_form"] = approval_form

        return parsed
