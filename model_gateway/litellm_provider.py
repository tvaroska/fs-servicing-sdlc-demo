"""LiteLLM `CustomLLM` provider replaying `config/scripted_model/*.yaml` offline (§3.6)."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import litellm
import yaml
from litellm import CustomLLM
from litellm.types.utils import Choices, Function, Message, ModelResponse, Usage

from bank.common.keys import REPO_ROOT
from model_gateway.masking import mask_text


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
        turns = load_yaml_scripted_turns(self._script_dir)
        user_texts: list[str] = []
        last_tool_payload: dict[str, Any] | None = None

        for msg in messages:
            role = str(msg.get("role") or "user")
            if role == "tool":
                raw_content = _extract_message_text(msg.get("content"))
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
                or "Request processed."
            )
            return ModelResponse(
                id="chatcmpl-scripted-tool-summary",
                model=model,
                choices=[
                    Choices(
                        index=0,
                        finish_reason="stop",
                        message=Message(role="assistant", content=mask_text(summary)),
                    )
                ],
                usage=Usage(prompt_tokens=32, completion_tokens=16, total_tokens=48),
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
                            model=model,
                            choices=[
                                Choices(
                                    index=0,
                                    finish_reason="tool_calls",
                                    message=msg_obj,
                                )
                            ],
                            usage=Usage(prompt_tokens=32, completion_tokens=16, total_tokens=48),
                        )

                    reply = mask_text(str(turn.get("response_text") or "Done."))
                    return ModelResponse(
                        id="chatcmpl-scripted-text",
                        model=model,
                        choices=[
                            Choices(
                                index=0,
                                finish_reason="stop",
                                message=Message(role="assistant", content=reply),
                            )
                        ],
                        usage=Usage(prompt_tokens=32, completion_tokens=16, total_tokens=48),
                    )

        return ModelResponse(
            id="chatcmpl-scripted-default",
            model=model,
            choices=[
                Choices(
                    index=0,
                    finish_reason="stop",
                    message=Message(
                        role="assistant",
                        content="How can I help with your accounts today?",
                    ),
                )
            ],
            usage=Usage(prompt_tokens=16, completion_tokens=12, total_tokens=28),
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
    """Register `scripted` in `litellm.custom_provider_map` for in-process `litellm` calls."""
    existing = list(getattr(litellm, "custom_provider_map", []) or [])
    if not any(item.get("provider") == "scripted" for item in existing if isinstance(item, dict)):
        existing.append({"provider": "scripted", "custom_handler": scripted_custom_llm})
        litellm.custom_provider_map = existing
    return scripted_custom_llm
