"""Callback and helper to write masked model calls to `records` (`POST /model-calls`, §3.6)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

import httpx
from litellm.integrations.custom_logger import CustomLogger

from bank.common.ids import HEADER_LITELLM_METADATA, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys
from model_gateway.masking import mask_messages, mask_text

if TYPE_CHECKING:
    from bank.records.store import RecordsStore

DEFAULT_RECORDS_URL = "http://localhost:8010"


def parse_litellm_metadata_header(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Extract `request_id`, `conversation_id`, and `agent` from `x-litellm-spend-logs-metadata`."""
    if not headers:
        return {}
    raw: Any = None
    for k, v in headers.items():
        if str(k).lower() == HEADER_LITELLM_METADATA.lower():
            raw = v
            break
    if not raw:
        return {}
    if isinstance(raw, Mapping):
        return {str(k): str(v) for k, v in raw.items()}
    try:
        parsed = json.loads(str(raw))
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


def _extract_callback_context(kwargs: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    litellm_params = kwargs.get("litellm_params")
    lp = dict(litellm_params) if isinstance(litellm_params, Mapping) else {}
    raw_meta = lp.get("metadata") or kwargs.get("metadata")
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    proxy_req = lp.get("proxy_server_request")
    pr = dict(proxy_req) if isinstance(proxy_req, Mapping) else {}

    headers: dict[str, Any] = {}
    for candidate in (pr.get("headers"), meta.get("headers"), kwargs.get("headers")):
        if isinstance(candidate, Mapping):
            headers.update(candidate)

    hdr_meta = parse_litellm_metadata_header(headers)
    spend_raw = meta.get("spend_logs_metadata")
    spend_meta: dict[str, str] = {}
    if isinstance(spend_raw, Mapping):
        spend_meta = {str(k): str(v) for k, v in spend_raw.items()}
    elif isinstance(spend_raw, str) and spend_raw.strip():
        try:
            parsed_spend = json.loads(spend_raw)
            if isinstance(parsed_spend, Mapping):
                spend_meta = {str(k): str(v) for k, v in parsed_spend.items()}
        except json.JSONDecodeError:
            pass

    request_id = str(
        hdr_meta.get("request_id")
        or spend_meta.get("request_id")
        or meta.get("request_id")
        or "req_gw"
    )
    conversation_id = str(
        hdr_meta.get("conversation_id")
        or spend_meta.get("conversation_id")
        or meta.get("conversation_id")
        or "conv_gw"
    )
    agent = str(
        hdr_meta.get("agent")
        or spend_meta.get("agent")
        or meta.get("agent")
        or meta.get("user_api_key_user_id")
        or "orchestrator"
    )
    model_alias = str(kwargs.get("model") or "fs-default")
    model_upstream = str(
        os.getenv("FS_MODEL_UPSTREAM") or lp.get("custom_llm_provider") or "scripted"
    )
    return request_id, conversation_id, agent, model_alias, model_upstream


def _extract_response_fields(response_obj: Any) -> tuple[str | None, list[str]]:
    if response_obj is None:
        return None, []
    choices = (
        response_obj.get("choices")
        if isinstance(response_obj, Mapping)
        else getattr(response_obj, "choices", None)
    )
    if not choices:
        return None, []
    first = choices[0]
    msg = first.get("message") if isinstance(first, Mapping) else getattr(first, "message", None)
    if msg is None:
        return None, []
    content = msg.get("content") if isinstance(msg, Mapping) else getattr(msg, "content", None)
    resp_text = str(content) if content else None
    raw_tcs = (
        msg.get("tool_calls") if isinstance(msg, Mapping) else getattr(msg, "tool_calls", None)
    )
    tool_names: list[str] = []
    for tc in raw_tcs or []:
        fn = tc.get("function") if isinstance(tc, Mapping) else getattr(tc, "function", None)
        if fn is not None:
            name = fn.get("name") if isinstance(fn, Mapping) else getattr(fn, "name", None)
            if name:
                tool_names.append(str(name))
    return resp_text, tool_names


class RecordsLoggerCallback(CustomLogger):
    """LiteLLM `CustomLogger` masking prompts pre-call and logging completions to `records`."""

    def __init__(
        self,
        *,
        records_store: RecordsStore | None = None,
        records_client: httpx.AsyncClient | None = None,
        records_url: str | None = None,
    ) -> None:
        super().__init__()
        self.records_store = records_store
        self.records_client = records_client
        self.records_url = records_url

    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict[str, Any],
        call_type: Any,
    ) -> dict[str, Any]:
        del cache, call_type
        raw_msgs = data.get("messages")
        if isinstance(raw_msgs, Sequence) and not isinstance(raw_msgs, (str, bytes, bytearray)):
            dict_msgs = [dict(m) for m in raw_msgs if isinstance(m, Mapping)]
            data["messages"] = mask_messages(dict_msgs)

        user_id = getattr(user_api_key_dict, "user_id", None)
        if not user_id and isinstance(user_api_key_dict, Mapping):
            user_id = user_api_key_dict.get("user_id") or user_api_key_dict.get("agent")
        if user_id:
            meta = data.get("metadata")
            meta_dict = dict(meta) if isinstance(meta, Mapping) else {}
            meta_dict.setdefault("agent", str(user_id))
            data["metadata"] = meta_dict
        return data

    async def async_log_success_event(
        self,
        kwargs: Any,
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        del start_time, end_time
        kw = dict(kwargs) if isinstance(kwargs, Mapping) else {}
        req_id, conv_id, agent, model_alias, model_upstream = _extract_callback_context(kw)
        raw_msgs = kw.get("messages")
        dict_msgs = (
            [dict(m) for m in raw_msgs if isinstance(m, Mapping)]
            if isinstance(raw_msgs, Sequence) and not isinstance(raw_msgs, (str, bytes, bytearray))
            else None
        )
        resp_text, tool_names = _extract_response_fields(response_obj)
        await log_model_call_to_records(
            request_id=req_id,
            conversation_id=conv_id,
            agent=agent,
            model_alias=model_alias,
            model_upstream=model_upstream,
            prompt_messages=dict_msgs,
            response_text=resp_text,
            tool_calls=tool_names,
            status="success",
            records_store=self.records_store,
            records_client=self.records_client,
            records_url=self.records_url,
        )

    async def async_log_failure_event(
        self,
        kwargs: Any,
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        del response_obj, start_time, end_time
        kw = dict(kwargs) if isinstance(kwargs, Mapping) else {}
        req_id, conv_id, agent, model_alias, model_upstream = _extract_callback_context(kw)
        raw_msgs = kw.get("messages")
        dict_msgs = (
            [dict(m) for m in raw_msgs if isinstance(m, Mapping)]
            if isinstance(raw_msgs, Sequence) and not isinstance(raw_msgs, (str, bytes, bytearray))
            else None
        )
        await log_model_call_to_records(
            request_id=req_id,
            conversation_id=conv_id,
            agent=agent,
            model_alias=model_alias,
            model_upstream=model_upstream,
            prompt_messages=dict_msgs,
            response_text=None,
            tool_calls=[],
            status="failure",
            records_store=self.records_store,
            records_client=self.records_client,
            records_url=self.records_url,
        )


records_logger_callback = RecordsLoggerCallback()
