"""Callback and helper to write masked model calls to `records` (`POST /model-calls`, §3.4)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from bank.common.ids import HEADER_LITELLM_METADATA, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys
from bank.records.store import RecordsStore
from model_gateway.masking import mask_messages, mask_text

DEFAULT_RECORDS_URL = "http://localhost:8010"


def parse_litellm_metadata_header(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Extract `request_id`, `conversation_id`, and `agent` from `x-litellm-spend-logs-metadata`."""
    if not headers:
        return {}
    raw = headers.get(HEADER_LITELLM_METADATA) or headers.get(HEADER_LITELLM_METADATA.lower())
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return {str(k): str(v) for k, v in parsed.items()}
    except json.JSONDecodeError:
        pass
    return {}


async def log_model_call_to_records(
    *,
    request_id: str,
    conversation_id: str,
    agent: str,
    model_alias: str = "fs-default",
    model_upstream: str = "scripted",
    prompt_messages: Sequence[Mapping[str, Any]] | None = None,
    response_text: str | None = None,
    tool_calls: Sequence[str] | None = None,
    status: str = "success",
    trace_id: str = "",
    records_store: RecordsStore | None = None,
    records_client: httpx.AsyncClient | None = None,
    records_url: str | None = None,
) -> dict[str, Any]:
    """Mask prompt/response content and record the model call in `records`."""
    masked_prompts = mask_messages(prompt_messages) if prompt_messages is not None else None
    masked_response = mask_text(response_text) if response_text is not None else None

    payload: dict[str, Any] = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "trace_id": trace_id,
        "agent": agent,
        "model_alias": model_alias,
        "model_upstream": model_upstream,
        "prompt_messages": masked_prompts,
        "response_text": masked_response,
        "tool_calls": list(tool_calls or []),
        "status": status,
    }
    if records_store is not None:
        return await records_store.log_model_call(payload)

    svc_key = load_service_keys()["model_gateway"]
    headers = {HEADER_SERVICE_KEY: svc_key}
    if records_client is not None:
        resp = await records_client.post("/model-calls", json=payload, headers=headers)
        return resp.json() if resp.status_code == 200 else payload

    base: str = records_url or os.getenv("FS_RECORDS_URL") or DEFAULT_RECORDS_URL
    async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
        resp = await client.post("/model-calls", json=payload, headers=headers)
        return resp.json() if resp.status_code == 200 else payload
