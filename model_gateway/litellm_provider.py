"""LiteLLM `CustomLLM` provider replaying `config/scripted_model/*.yaml` offline (§3.6)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import litellm
import yaml
from litellm import CustomLLM
from litellm.types.utils import Choices, Function, Message, ModelResponse, Usage

from bank.common.clients import ControlPlaneClient, RecordsClient
from bank.common.keys import REPO_ROOT
from model_gateway.custom_auth import set_default_control_plane_client
from model_gateway.masking import mask_text
from model_gateway.records_logger import records_logger_callback

ADDRESS_FOLLOWUP_QUESTION = (
    "Is there an apartment number, and should we keep your mailing PO Box or replace it too?"
)


def _resolve_script_dir() -> Path:
    cfg = os.getenv("FS_CONFIG_DIR")
    if cfg:
        candidate = Path(cfg) / "scripted_model"
        if candidate.is_dir():
            return candidate
    return REPO_ROOT / "config" / "scripted_model"


def load_yaml_scripted_turns(script_dir: Path | None = None) -> list[dict[str, Any]]:
    """Load all turn rules from `config/scripted_model/*.yaml` without importing `google.adk`."""
    base = script_dir or _resolve_script_dir()
    turns: list[dict[str, Any]] = []
    if base.is_dir():
        for p in sorted(base.glob("*.yaml")):
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            turns.extend(raw.get("turns") or [])
    return turns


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
        self._script_dir = script_dir

    def _build_response(
        self,
        model: str,
        messages: Sequence[Mapping[str, Any]],
    ) -> ModelResponse:
        upstream_model = model if model.startswith("scripted/") else f"scripted/{model}"
        turns = load_yaml_scripted_turns(self._script_dir)
        user_texts: list[str] = []
        system_texts: list[str] = []
        tool_id_to_name: dict[str, str] = {}
        last_assistant_tool_name: str | None = None
        last_tool_name: str | None = None
        last_tool_payload: dict[str, Any] | None = None

        for msg in messages:
            role = str(msg.get("role") or "user")
            if role == "system":
                sys_txt = _extract_message_text(msg.get("content"))
                if sys_txt:
                    system_texts.append(sys_txt)
            elif role == "assistant":
                raw_tcs = msg.get("tool_calls")
                if isinstance(raw_tcs, Sequence):
                    for tc in raw_tcs:
                        if isinstance(tc, Mapping):
                            tc_id = str(tc.get("id") or "")
                            fn = tc.get("function")
                            fn_name = (
                                str(fn.get("name") or "")
                                if isinstance(fn, Mapping)
                                else ""
                            )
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

        is_address_specialist = any(
            "address change specialist" in s.lower() for s in system_texts
        )
        if is_address_specialist and last_tool_payload is not None:
            if last_tool_name == "submit_change":
                status = str(last_tool_payload.get("status") or "completed")
                return _build_text_response(upstream_model, status)
            if last_tool_name == "check_address":
                if not last_tool_payload.get("valid", False):
                    reason = str(last_tool_payload.get("reason") or "Invalid address")
                    return _build_text_response(upstream_model, reason)
                if last_tool_payload.get("needs_followup", False):
                    return _build_text_response(upstream_model, ADDRESS_FOLLOWUP_QUESTION)
                return _build_tool_call_response(
                    upstream_model,
                    [
                        {
                            "name": "propose_change",
                            "args": {
                                "street": str(last_tool_payload.get("street") or ""),
                                "city": str(last_tool_payload.get("city") or ""),
                                "state": str(last_tool_payload.get("state") or ""),
                                "zip_code": str(last_tool_payload.get("zip_code") or ""),
                                "replace_mailing": bool(
                                    last_tool_payload.get("replace_mailing", False)
                                ),
                            },
                        }
                    ],
                )
            if last_tool_name == "propose_change":
                return _build_text_response(upstream_model, "ready")

        if last_tool_payload is not None:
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
            summary = str(
                scripted_after_tool
                or last_tool_payload.get("message")
                or last_tool_payload.get("question")
                or last_tool_payload.get("summary")
                or last_tool_payload.get("error")
                or "Request processed."
            )
            return _build_text_response(upstream_model, summary)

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
                        return _build_tool_call_response(upstream_model, raw_tcs)
                    reply = str(turn.get("response_text") or "Done.")
                    return _build_text_response(upstream_model, reply)

        if is_address_specialist:
            return _build_tool_call_response(
                upstream_model, [{"name": "check_address", "args": {}}]
            )

        return _build_text_response(
            upstream_model, "How can I help with your accounts today?"
        )

    def completion(
        self,
        model: str,
        messages: list[Any],
        *args: Any,
        **kwargs: Any,
    ) -> ModelResponse:
        del args, kwargs
        return self._build_response(model, messages)

    async def acompletion(
        self,
        model: str,
        messages: list[Any],
        *args: Any,
        **kwargs: Any,
    ) -> ModelResponse:
        del args, kwargs
        return self._build_response(model, messages)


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
    """ASGI adapter around `litellm.proxy.proxy_server.app` (`model_gateway/config.yaml`)."""

    def __init__(
        self,
        *,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
    ) -> None:
        self.records_client = records_client
        self.control_plane_client = control_plane_client

    async def _ensure_initialized(self) -> Any:
        global _PROXY_INITIALIZED
        from litellm.proxy import proxy_server

        if not _PROXY_INITIALIZED or getattr(proxy_server, "llm_router", None) is None:
            async with _PROXY_INIT_LOCK:
                if not _PROXY_INITIALIZED or getattr(proxy_server, "llm_router", None) is None:
                    prev_upstream = os.environ.get("FS_MODEL_UPSTREAM")
                    if not prev_upstream or not prev_upstream.startswith(
                        ("scripted/", "vertex_ai/", "gemini/", "openai/")
                    ):
                        os.environ["FS_MODEL_UPSTREAM"] = "scripted/fs-default"
                    os.environ.setdefault("FS_MODEL_LOCATION", "us-central1")
                    try:
                        await proxy_server.initialize(
                            config=str(REPO_ROOT / "model_gateway" / "config.yaml")
                        )
                        _PROXY_INITIALIZED = True
                    finally:
                        if prev_upstream is not None:
                            os.environ["FS_MODEL_UPSTREAM"] = prev_upstream
        return proxy_server.app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        app = await self._ensure_initialized()
        if self.records_client is not None:
            records_logger_callback.records_client = self.records_client
        if self.control_plane_client is not None:
            set_default_control_plane_client(self.control_plane_client)
        await app(scope, receive, send)


def get_litellm_proxy_app(
    *,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
) -> _LazyLiteLLMProxyASGI:
    """Return an ASGI wrapper over the real `litellm.proxy.proxy_server.app` (`config.yaml`)."""
    if records_client is not None:
        records_logger_callback.records_client = records_client
    if control_plane_client is not None:
        set_default_control_plane_client(control_plane_client)
    return _LazyLiteLLMProxyASGI(
        records_client=records_client,
        control_plane_client=control_plane_client,
    )
