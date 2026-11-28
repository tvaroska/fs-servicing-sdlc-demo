"""Callback and helper to write masked model calls to `records` (`POST /model-calls`, `ADR-012`)."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import Any

import httpx
from litellm.integrations.custom_logger import CustomLogger

from bank.common.clients import RecordsClient
from bank.common.events import ModelCallWrite
from bank.common.ids import HEADER_LITELLM_METADATA
from model_gateway.masking import mask_messages, mask_text

DEFAULT_MAX_TOKENS = 4096

_PROXY_RECORDS_CLIENT: ContextVar[RecordsClient | httpx.AsyncClient | None] = ContextVar(
    "fs_proxy_records_client", default=None
)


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
    model_upstream: str = "scripted/fs-default",
    prompt_messages: Sequence[Mapping[str, Any]] | None = None,
    response_text: str | None = None,
    tool_calls: Sequence[str] | None = None,
    status: str = "success",
    trace_id: str = "",
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    records_url: str | None = None,
) -> dict[str, Any]:
    """Mask prompt/response content and record the model call in `records` over HTTP."""
    masked_prompts = mask_messages(prompt_messages) if prompt_messages is not None else None
    masked_response = mask_text(response_text) if response_text is not None else None

    payload = ModelCallWrite(
        request_id=request_id,
        conversation_id=conversation_id,
        trace_id=trace_id,
        agent=agent,
        model_alias=model_alias,
        model_upstream=model_upstream,
        prompt_messages=masked_prompts,
        response_text=masked_response,
        tool_calls=[str(t) for t in (tool_calls or [])],
        status=status,
    )
    active_client = records_client if records_client is not None else _PROXY_RECORDS_CLIENT.get()
    if isinstance(active_client, RecordsClient):
        record = await active_client.log_model_call(payload)
        return record.model_dump(mode="json")

    owned = active_client is None
    rec_typed = RecordsClient.coerce(
        active_client,
        base_url=records_url,
        caller_service="model_gateway",
    )
    try:
        record = await rec_typed.log_model_call(payload)
        return record.model_dump(mode="json")
    finally:
        if owned:
            await rec_typed.aclose()


def _resolve_actual_upstream(
    kwargs: Mapping[str, Any],
    response_obj: Any = None,
) -> str:
    """Resolve the upstream model actually called by the gateway (never an env default)."""
    litellm_params = kwargs.get("litellm_params")
    lp = dict(litellm_params) if isinstance(litellm_params, Mapping) else {}
    hidden = getattr(response_obj, "_hidden_params", None)
    hidden_dict = dict(hidden) if isinstance(hidden, Mapping) else {}

    provider = str(
        hidden_dict.get("custom_llm_provider")
        or lp.get("custom_llm_provider")
        or kwargs.get("custom_llm_provider")
        or ""
    ).strip()

    router_model = ""
    with contextlib.suppress(Exception):
        from litellm.proxy import proxy_server

        router = getattr(proxy_server, "llm_router", None)
        model_list = getattr(router, "model_list", None) if router is not None else None
        if isinstance(model_list, Sequence):
            target_alias = str(kwargs.get("model") or "fs-default").split("/", 1)[-1]
            for entry in model_list:
                if isinstance(entry, Mapping) and entry.get("model_name") == target_alias:
                    entry_lp = entry.get("litellm_params")
                    if isinstance(entry_lp, Mapping) and entry_lp.get("model"):
                        router_model = str(entry_lp["model"]).strip()
                        break
    if not provider and "/" in router_model:
        provider = router_model.split("/", 1)[0]

    resp_model: Any = None
    if response_obj is not None:
        resp_model = (
            response_obj.get("model")
            if isinstance(response_obj, Mapping)
            else getattr(response_obj, "model", None)
        )
    if not resp_model or str(resp_model) == "fs-default":
        resp_model = lp.get("model") or router_model or kwargs.get("model")

    model_str = str(resp_model or "").strip()
    if "/" in model_str:
        return model_str
    if provider and model_str:
        return f"{provider}/{model_str}"
    if router_model:
        return router_model
    if provider:
        return f"{provider}/fs-default"
    if model_str:
        return f"scripted/{model_str}"
    return "scripted/fs-default"


def _extract_callback_context(
    kwargs: Mapping[str, Any],
    response_obj: Any = None,
    user_api_key_dict: Any = None,
) -> tuple[str, str, str, str, str]:
    litellm_params = kwargs.get("litellm_params")
    lp = dict(litellm_params) if isinstance(litellm_params, Mapping) else {}
    raw_meta = lp.get("metadata") or kwargs.get("metadata")
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    req_meta_raw = meta.get("requester_metadata") or kwargs.get("litellm_metadata")
    req_meta = dict(req_meta_raw) if isinstance(req_meta_raw, Mapping) else {}

    proxy_req = lp.get("proxy_server_request") or kwargs.get("proxy_server_request")
    pr = dict(proxy_req) if isinstance(proxy_req, Mapping) else {}

    headers: dict[str, Any] = {}
    for candidate in (
        pr.get("headers"),
        meta.get("headers"),
        req_meta.get("headers"),
        kwargs.get("headers"),
    ):
        if isinstance(candidate, Mapping):
            headers.update(candidate)

    hdr_meta = parse_litellm_metadata_header(headers)
    spend_raw = meta.get("spend_logs_metadata") or req_meta.get("spend_logs_metadata")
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

    user_id: str | None = None
    user_meta: dict[str, str] = {}
    if user_api_key_dict is not None:
        user_id = getattr(user_api_key_dict, "user_id", None)
        raw_um = getattr(user_api_key_dict, "metadata", None)
        if isinstance(user_api_key_dict, Mapping):
            if not user_id:
                user_id = user_api_key_dict.get("user_id") or user_api_key_dict.get("agent")
            if raw_um is None:
                raw_um = user_api_key_dict.get("metadata")
        if isinstance(raw_um, Mapping):
            user_meta = {str(k): str(v) for k, v in raw_um.items()}

    request_id = str(
        hdr_meta.get("request_id")
        or user_meta.get("request_id")
        or spend_meta.get("request_id")
        or meta.get("request_id")
        or req_meta.get("request_id")
        or "req_gw"
    )
    conversation_id = str(
        hdr_meta.get("conversation_id")
        or user_meta.get("conversation_id")
        or spend_meta.get("conversation_id")
        or meta.get("conversation_id")
        or req_meta.get("conversation_id")
        or "conv_gw"
    )
    agent = str(
        user_id
        or hdr_meta.get("agent")
        or user_meta.get("agent")
        or spend_meta.get("agent")
        or meta.get("agent")
        or req_meta.get("agent")
        or meta.get("user_api_key_user_id")
        or "orchestrator"
    )
    raw_alias = str(kwargs.get("model") or "fs-default")
    model_alias = raw_alias.split("/", 1)[-1] if "/" in raw_alias else raw_alias
    model_upstream = _resolve_actual_upstream(kwargs, response_obj=response_obj)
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
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        records_url: str | None = None,
        proxy_hook_only: bool = False,
    ) -> None:
        super().__init__()
        self.records_client = records_client
        self.records_url = records_url
        self.proxy_hook_only = proxy_hook_only
        self._pooled_client: RecordsClient | None = None

    def _resolve_records_client(self) -> RecordsClient | httpx.AsyncClient:
        ctx_client = _PROXY_RECORDS_CLIENT.get()
        if ctx_client is not None:
            return ctx_client
        if self.records_client is not None:
            return self.records_client
        if self._pooled_client is None:
            self._pooled_client = RecordsClient(
                base_url=self.records_url,
                caller_service="model_gateway",
            )
        return self._pooled_client

    async def aclose(self) -> None:
        """Close the shared `RecordsClient` HTTP pool if owned by this callback."""
        if self._pooled_client is not None:
            await self._pooled_client.aclose()
            self._pooled_client = None

    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict[str, Any],
        call_type: Any,
    ) -> dict[str, Any]:
        del cache, call_type
        if bool(data.get("stream")):
            msg = "Streaming (stream=true) is disabled on model gateway"
            raise ValueError(msg)

        # Bound default output tokens so partner upstreams do not reject high defaults.
        raw_max = data.get("max_tokens")
        is_oversized_int = (
            isinstance(raw_max, int)
            and not isinstance(raw_max, bool)
            and raw_max > DEFAULT_MAX_TOKENS
        )
        if raw_max is None or is_oversized_int:
            data["max_tokens"] = DEFAULT_MAX_TOKENS

        raw_msgs = data.get("messages")
        if isinstance(raw_msgs, Sequence) and not isinstance(raw_msgs, (str, bytes, bytearray)):
            dict_msgs = [dict(m) for m in raw_msgs if isinstance(m, Mapping)]
            data["messages"] = mask_messages(dict_msgs)

        user_id = getattr(user_api_key_dict, "user_id", None)
        if not user_id and isinstance(user_api_key_dict, Mapping):
            user_id = user_api_key_dict.get("user_id") or user_api_key_dict.get("agent")
        meta = data.get("metadata")
        meta_dict = dict(meta) if isinstance(meta, Mapping) else {}
        if user_id:
            meta_dict["agent"] = str(user_id)
        data["metadata"] = meta_dict
        return data

    async def async_post_call_success_hook(
        self,
        data: dict[str, Any],
        user_api_key_dict: Any,
        response: Any,
    ) -> Any:
        """Log synchronously to `records` before `/v1/chat/completions` returns."""
        req_id, conv_id, agent, model_alias, model_upstream = _extract_callback_context(
            data, response_obj=response, user_api_key_dict=user_api_key_dict
        )
        raw_msgs = data.get("messages")
        dict_msgs = (
            [dict(m) for m in raw_msgs if isinstance(m, Mapping)]
            if isinstance(raw_msgs, Sequence) and not isinstance(raw_msgs, (str, bytes, bytearray))
            else None
        )
        resp_text, tool_names = _extract_response_fields(response)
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
            records_client=self._resolve_records_client(),
            records_url=self.records_url,
        )
        return response

    async def async_post_call_failure_hook(
        self,
        request_data: dict[str, Any],
        original_exception: Exception,
        user_api_key_dict: Any,
        traceback_str: str | None = None,
    ) -> Any:
        del original_exception, traceback_str
        req_id, conv_id, agent, model_alias, model_upstream = _extract_callback_context(
            request_data, user_api_key_dict=user_api_key_dict
        )
        raw_msgs = request_data.get("messages")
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
            records_client=self._resolve_records_client(),
            records_url=self.records_url,
        )
        return None

    async def async_log_success_event(
        self,
        kwargs: Any,
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        del start_time, end_time
        if self.proxy_hook_only:
            return
        kw = dict(kwargs) if isinstance(kwargs, Mapping) else {}
        req_id, conv_id, agent, model_alias, model_upstream = _extract_callback_context(
            kw, response_obj=response_obj
        )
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
            records_client=self._resolve_records_client(),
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
        if self.proxy_hook_only:
            return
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
            records_client=self._resolve_records_client(),
            records_url=self.records_url,
        )


records_logger_callback = RecordsLoggerCallback(proxy_hook_only=True)
