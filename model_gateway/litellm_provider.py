"""LiteLLM `CustomLLM` provider replaying per-agent YAML scripts loaded once (§3.6)."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import litellm
import yaml
from litellm.llms.custom_llm import CustomLLM
from litellm.types.utils import Choices, Function, Message, ModelResponse, Usage

from bank.common.clients import ControlPlaneClient, RecordsClient
from bank.common.keys import REPO_ROOT
from model_gateway.custom_auth import (
    _PROXY_REVOKED_CACHE,
    RevokedKeyCache,
    lock_down_proxy_app,
)
from model_gateway.masking import mask_text
from model_gateway.records_logger import (
    _PROXY_RECORDS_CLIENT,
    parse_litellm_metadata_header,
)

DEFAULT_SCRIPT_DIR = REPO_ROOT / "config" / "scripted_model"
_TODAY_PLUS_RE = re.compile(r"\{\{TODAY_PLUS_(\d+)\}\}")


def _expand_date_tokens(value: Any, *, today: date | None = None) -> Any:
    if isinstance(value, str):
        base = today or date.today()
        return _TODAY_PLUS_RE.sub(
            lambda m: (base + timedelta(days=int(m.group(1)))).isoformat(),
            value,
        )
    if isinstance(value, Mapping):
        return {k: _expand_date_tokens(v, today=today) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_date_tokens(v, today=today) for v in value]
    return value


def load_agent_scripts(script_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load one YAML script per agent (`orchestrator.yaml`, `address_change.yaml`) once."""
    base = script_dir or DEFAULT_SCRIPT_DIR
    scripts: dict[str, dict[str, Any]] = {}
    if base.is_dir():
        for path in sorted(base.glob("*.yaml")):
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if isinstance(raw, Mapping):
                agent_name = str(raw.get("agent") or path.stem)
                scripts[agent_name] = dict(raw)
    return scripts


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and item.get("text"):
                parts.append(str(item["text"]))
        return "\n".join(parts)
    return ""


def _resolve_caller_agent(kwargs: Mapping[str, Any]) -> str:
    for key in ("metadata", "litellm_metadata"):
        raw = kwargs.get(key)
        if isinstance(raw, Mapping) and raw.get("agent"):
            return str(raw["agent"])
    lp = kwargs.get("litellm_params")
    if isinstance(lp, Mapping):
        lp_meta = lp.get("metadata")
        if isinstance(lp_meta, Mapping) and lp_meta.get("agent"):
            return str(lp_meta["agent"])
        pr = lp.get("proxy_server_request")
        if isinstance(pr, Mapping) and isinstance(pr.get("headers"), Mapping):
            hdr = parse_litellm_metadata_header(pr["headers"])
            if hdr.get("agent"):
                return hdr["agent"]
    raw_headers = kwargs.get("headers")
    if isinstance(raw_headers, Mapping):
        hdr = parse_litellm_metadata_header(raw_headers)
        if hdr.get("agent"):
            return hdr["agent"]
    return "orchestrator"


def _materialize_tool_calls(
    raw_tcs: Sequence[Mapping[str, Any]],
    tool_payload: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    materialized: list[dict[str, Any]] = []
    for tc in raw_tcs:
        args = _expand_date_tokens(dict(tc.get("args") or {}))
        from_payload = tc.get("args_from_payload")
        if isinstance(from_payload, Mapping) and tool_payload is not None:
            for field_name, default_val in from_payload.items():
                val = tool_payload.get(field_name, default_val)
                if isinstance(default_val, bool):
                    args[str(field_name)] = bool(val)
                elif isinstance(default_val, str):
                    args[str(field_name)] = str(val or default_val)
                else:
                    args[str(field_name)] = val
        materialized.append({"name": str(tc["name"]), "args": args})
    return materialized


def _build_tool_call_response(
    upstream_model: str,
    raw_tcs: Sequence[Mapping[str, Any]],
) -> ModelResponse:
    sig = base64.b64encode(b"scripted-thought-sig-v1").decode("ascii")
    tc_dicts: list[dict[str, Any]] = []
    for idx, tc in enumerate(raw_tcs):
        fn = Function(
            name=str(tc["name"]),
            arguments=json.dumps(tc.get("args") or {}),
        )
        tc_dicts.append(
            {
                "id": f"call_scripted_{idx + 1}",
                "type": "function",
                "function": {
                    "name": fn.name,
                    "arguments": fn.arguments,
                },
                "provider_specific_fields": {"thought_signature": sig},
                "extra_content": {"google": {"thought_signature": sig}},
            }
        )
    msg_obj = Message(
        role="assistant",
        content=None,
        tool_calls=tc_dicts,
    )
    return ModelResponse(
        id="chatcmpl-scripted-tools",
        model=upstream_model,
        choices=[
            Choices(
                index=0,
                finish_reason="tool_calls",
                message=msg_obj,
            )
        ],
        usage=Usage(prompt_tokens=32, completion_tokens=16, total_tokens=48),
    )


def _build_text_response(upstream_model: str, text: str) -> ModelResponse:
    return ModelResponse(
        id="chatcmpl-scripted-text",
        model=upstream_model,
        choices=[
            Choices(
                index=0,
                finish_reason="stop",
                message=Message(role="assistant", content=mask_text(text)),
            )
        ],
        usage=Usage(prompt_tokens=32, completion_tokens=16, total_tokens=48),
    )


class ScriptedCustomLLM(CustomLLM):
    """Deterministic offline `CustomLLM` provider registered under `scripted/*` in LiteLLM."""

    def __init__(self, script_dir: Path | None = None) -> None:
        super().__init__()
        self._scripts_by_agent = load_agent_scripts(script_dir)

    def _build_response(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        agent_name: str,
    ) -> ModelResponse:
        upstream_model = model if model.startswith("scripted/") else f"scripted/{model}"
        script = self._scripts_by_agent.get(agent_name) or self._scripts_by_agent.get(
            "orchestrator", {}
        )
        turns: list[Mapping[str, Any]] = list(script.get("turns") or [])
        after_tool_rules: list[Mapping[str, Any]] = list(script.get("after_tool_rules") or [])

        user_texts: list[str] = []
        tool_id_to_name: dict[str, str] = {}
        last_assistant_tool_name: str | None = None
        last_tool_name: str | None = None
        last_tool_payload: dict[str, Any] | None = None

        for msg in messages:
            role = str(msg.get("role") or "user")
            if role == "assistant":
                raw_tcs = msg.get("tool_calls")
                if isinstance(raw_tcs, Sequence):
                    for tc in raw_tcs:
                        if isinstance(tc, Mapping):
                            tc_id = str(tc.get("id") or "")
                            fn = tc.get("function")
                            fn_name = str(fn.get("name") or "") if isinstance(fn, Mapping) else ""
                            if tc_id and fn_name:
                                tool_id_to_name[tc_id] = fn_name
                            if fn_name:
                                last_assistant_tool_name = fn_name
            elif role == "tool":
                raw_content = _extract_message_text(msg.get("content"))
                tc_id = str(msg.get("tool_call_id") or "")
                last_tool_name = (
                    str(msg.get("name") or "")
                    or tool_id_to_name.get(tc_id)
                    or last_assistant_tool_name
                )
                try:
                    parsed = json.loads(raw_content)
                    last_tool_payload = dict(parsed) if isinstance(parsed, Mapping) else {}
                except json.JSONDecodeError:
                    last_tool_payload = {"message": raw_content}
            elif role == "user":
                txt = _extract_message_text(msg.get("content"))
                if txt:
                    user_texts.append(txt)
                    last_tool_payload = None
                    last_tool_name = None
                    last_assistant_tool_name = None

        if last_tool_payload is not None:
            for rule in after_tool_rules:
                expected_tool = rule.get("tool_name")
                if expected_tool and str(expected_tool) != last_tool_name:
                    continue
                false_field = rule.get("when_field_false")
                if false_field and bool(last_tool_payload.get(str(false_field), False)):
                    continue
                true_field = rule.get("when_field_true")
                if true_field and not bool(last_tool_payload.get(str(true_field), False)):
                    continue
                rule_tcs = list(rule.get("tool_calls") or [])
                if rule_tcs:
                    return _build_tool_call_response(
                        upstream_model,
                        _materialize_tool_calls(rule_tcs, last_tool_payload),
                    )
                reply_field = rule.get("reply_from_field")
                if reply_field:
                    reply_val = str(
                        last_tool_payload.get(str(reply_field))
                        or rule.get("default_reply")
                        or "Done."
                    )
                    return _build_text_response(upstream_model, reply_val)
                if rule.get("response_text"):
                    return _build_text_response(upstream_model, str(rule["response_text"]))

            last_user_for_tool = user_texts[-1] if user_texts else ""
            scripted_after_tool: str | None = None
            if last_user_for_tool:
                for turn in turns:
                    needle = str(turn.get("match_substring") or "")
                    if (
                        needle
                        and needle.lower() in last_user_for_tool.lower()
                        and turn.get("response_text")
                    ):
                        scripted_after_tool = str(turn["response_text"])
                        break
            if scripted_after_tool:
                return _build_text_response(upstream_model, scripted_after_tool)

            fallback_fields = list(
                script.get("after_tool_fallback_fields")
                or ["message", "question", "summary", "error"]
            )
            for fname in fallback_fields:
                if last_tool_payload.get(str(fname)):
                    return _build_text_response(upstream_model, str(last_tool_payload[str(fname)]))
            return _build_text_response(
                upstream_model,
                str(script.get("after_tool_default_reply") or "Request processed."),
            )

        last_user = user_texts[-1] if user_texts else ""
        combined = "\n".join(user_texts)
        for candidate in (last_user, combined):
            if not candidate:
                continue
            for turn in turns:
                needle = str(turn.get("match_substring") or "")
                if needle and needle.lower() in candidate.lower():
                    raw_tcs = list(turn.get("tool_calls") or [])
                    if raw_tcs:
                        return _build_tool_call_response(
                            upstream_model, _materialize_tool_calls(raw_tcs)
                        )
                    reply = str(turn.get("response_text") or "Done.")
                    return _build_text_response(upstream_model, reply)

        default_tcs = list(script.get("default_tool_calls") or [])
        if default_tcs:
            return _build_tool_call_response(upstream_model, _materialize_tool_calls(default_tcs))

        return _build_text_response(
            upstream_model,
            str(script.get("default_response_text") or "How can I help with your accounts today?"),
        )

    def completion(
        self,
        model: str,
        messages: list[Any],
        *args: Any,
        **kwargs: Any,
    ) -> ModelResponse:
        del args
        agent_name = _resolve_caller_agent(kwargs)
        return self._build_response(model, messages, agent_name=agent_name)

    async def acompletion(
        self,
        model: str,
        messages: list[Any],
        *args: Any,
        **kwargs: Any,
    ) -> ModelResponse:
        del args
        agent_name = _resolve_caller_agent(kwargs)
        return self._build_response(model, messages, agent_name=agent_name)


scripted_custom_llm = ScriptedCustomLLM()


def register_scripted_provider() -> ScriptedCustomLLM:
    """Register `scripted` in `litellm.custom_provider_map` for LiteLLM router calls."""
    existing = list(getattr(litellm, "custom_provider_map", []) or [])
    if not any(item.get("provider") == "scripted" for item in existing if isinstance(item, dict)):
        existing.append({"provider": "scripted", "custom_handler": scripted_custom_llm})
        litellm.custom_provider_map = existing
    return scripted_custom_llm


_PROXY_INIT_LOCK = asyncio.Lock()
_PROXY_INITIALIZED = False


class _LazyLiteLLMProxyASGI:
    """Test-scoped ASGI adapter around `litellm.proxy.proxy_server.app` (`config.yaml`)."""

    def __init__(
        self,
        *,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    ) -> None:
        self._records_client = (
            RecordsClient.coerce(records_client, caller_service="model_gateway")
            if records_client is not None
            else None
        )
        self._revoked_cache = RevokedKeyCache(control_plane_client=control_plane_client)

    async def aclose(self) -> None:
        if self._records_client is not None:
            await self._records_client.aclose()
        await self._revoked_cache.aclose()

    async def ensure_initialized(self) -> Any:
        """Eagerly initialize the LiteLLM router (`config.yaml`) before caller env changes."""
        return await self._ensure_initialized()

    async def _ensure_initialized(self) -> Any:
        global _PROXY_INITIALIZED
        from litellm.proxy import proxy_server

        if not _PROXY_INITIALIZED or getattr(proxy_server, "llm_router", None) is None:
            async with _PROXY_INIT_LOCK:
                if not _PROXY_INITIALIZED or getattr(proxy_server, "llm_router", None) is None:
                    proxy_init: Any = proxy_server.initialize
                    await proxy_init(config=str(REPO_ROOT / "model_gateway" / "config.yaml"))
                    lock_down_proxy_app(proxy_server.app)
                    _PROXY_INITIALIZED = True
        return proxy_server.app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        app = await self._ensure_initialized()
        tok_cache = _PROXY_REVOKED_CACHE.set(self._revoked_cache)
        tok_rec = (
            _PROXY_RECORDS_CLIENT.set(self._records_client)
            if self._records_client is not None
            else None
        )
        try:
            await app(scope, receive, send)
        finally:
            if tok_rec is not None:
                _PROXY_RECORDS_CLIENT.reset(tok_rec)
            _PROXY_REVOKED_CACHE.reset(tok_cache)


def get_litellm_proxy_app(
    *,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
) -> _LazyLiteLLMProxyASGI:
    """Return an isolated ASGI wrapper over `litellm.proxy.proxy_server.app` for test clients."""
    return _LazyLiteLLMProxyASGI(
        records_client=records_client,
        control_plane_client=control_plane_client,
    )
