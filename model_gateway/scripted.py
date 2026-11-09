"""Scripted model provider for offline deterministic ADK testing (Build Plan §3.4, `ADR-012`)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

import httpx
import yaml
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types
from pydantic import Field, PrivateAttr

from bank.common.clients import ControlPlaneClient, RecordsClient
from bank.common.keys import REPO_ROOT, load_model_keys
from model_gateway.custom_auth import RevokedKeyCache, verify_model_caller_key
from model_gateway.masking import mask_messages
from model_gateway.records_logger import log_model_call_to_records

DEFAULT_SCRIPT_DIR = REPO_ROOT / "config" / "scripted_model"


def load_scripted_turns(script_path: Path | None = None) -> list[dict[str, Any]]:
    """Load turn definitions from a YAML file or all files in `config/scripted_model/`."""
    if script_path is not None and script_path.is_file():
        raw = yaml.safe_load(script_path.read_text(encoding="utf-8")) or {}
        return list(raw.get("turns") or [])
    turns: list[dict[str, Any]] = []
    if DEFAULT_SCRIPT_DIR.is_dir():
        for p in sorted(DEFAULT_SCRIPT_DIR.glob("*.yaml")):
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            turns.extend(raw.get("turns") or [])
    return turns


def _extract_prompt_messages(llm_request: LlmRequest) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for content in llm_request.contents or []:
        role = str(content.role or "user")
        texts: list[str] = []
        for part in content.parts or []:
            if part.text:
                texts.append(part.text)
            elif part.function_call is not None:
                texts.append(f"[tool_call:{part.function_call.name}]")
            elif part.function_response is not None:
                texts.append(f"[tool_response:{part.function_response.name}]")
        messages.append({"role": role, "content": "\n".join(texts)})
    return messages


class ScriptedGatewayLlm(BaseLlm):
    """ADK `BaseLlm` enforcing Model Gateway auth, PII masking, and `records` HTTP logging."""

    model: str = "fs-default"
    agent_name: str = Field(default="orchestrator")
    api_key: str | None = Field(default=None)

    _handler: Callable[[LlmRequest], LlmResponse] | None = PrivateAttr(default=None)
    _turns: list[dict[str, Any]] = PrivateAttr(default_factory=list)
    _records_client: RecordsClient | httpx.AsyncClient | None = PrivateAttr(default=None)
    _records_url: str | None = PrivateAttr(default=None)
    _revoked_cache: RevokedKeyCache | None = PrivateAttr(default=None)
    _request_id: str = PrivateAttr(default="req_scripted")
    _conversation_id: str = PrivateAttr(default="conv_scripted")

    def __init__(
        self,
        *,
        agent_name: str = "orchestrator",
        api_key: str | None = None,
        handler: Callable[[LlmRequest], LlmResponse] | None = None,
        script_path: Path | None = None,
        records_client: RecordsClient | httpx.AsyncClient | None = None,
        records_url: str | None = None,
        control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
        control_plane_url: str | None = None,
        revoked_cache: RevokedKeyCache | None = None,
    ) -> None:
        super().__init__(model="fs-default")
        self.agent_name = agent_name
        self.api_key = api_key
        self._handler = handler
        self._turns = load_scripted_turns(script_path)
        self._records_client = records_client
        self._records_url = records_url
        self._revoked_cache = revoked_cache or RevokedKeyCache(
            control_plane_client=control_plane_client,
            control_plane_url=control_plane_url,
        )

    def set_context(self, *, request_id: str, conversation_id: str) -> None:
        self._request_id = request_id
        self._conversation_id = conversation_id

    @property
    def handler(self) -> Callable[[LlmRequest], LlmResponse] | None:
        return self._handler

    @handler.setter
    def handler(self, fn: Callable[[LlmRequest], LlmResponse] | None) -> None:
        self._handler = fn

    def _default_turn_response(self, llm_request: LlmRequest) -> LlmResponse:
        last_fn_resp: dict[str, Any] | None = None
        user_texts: list[str] = []
        for content in llm_request.contents or []:
            role = str(content.role or "user")
            for part in content.parts or []:
                if part.function_response is not None:
                    last_fn_resp = dict(part.function_response.response or {})
                elif part.text and role == "user":
                    user_texts.append(part.text)
                    last_fn_resp = None

        last_user = user_texts[-1] if user_texts else ""
        if last_fn_resp is not None:
            scripted_after_tool: str | None = None
            if last_user:
                for turn in self._turns:
                    needle = str(turn.get("match_substring") or "")
                    if (
                        needle
                        and needle.lower() in last_user.lower()
                        and turn.get("response_text")
                    ):
                        scripted_after_tool = str(turn["response_text"])
                        break
            reply_msg = str(
                scripted_after_tool
                or last_fn_resp.get("message")
                or last_fn_resp.get("question")
                or last_fn_resp.get("summary")
                or "Request processed."
            )
            return LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part.from_text(text=reply_msg)],
                )
            )

        combined = "\n".join(user_texts)
        for candidate_text in (last_user, combined):
            if not candidate_text:
                continue
            for turn in self._turns:
                needle = str(turn.get("match_substring") or "")
                if needle and needle.lower() in candidate_text.lower():
                    tcalls = list(turn.get("tool_calls") or [])
                    if tcalls:
                        parts = [
                            genai_types.Part.from_function_call(
                                name=str(tc["name"]),
                                args=dict(tc.get("args") or {}),
                            )
                            for tc in tcalls
                        ]
                        return LlmResponse(content=genai_types.Content(role="model", parts=parts))
                    resp_text = str(turn.get("response_text") or "Done.")
                    return LlmResponse(
                        content=genai_types.Content(
                            role="model",
                            parts=[genai_types.Part.from_text(text=resp_text)],
                        )
                    )

        return LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text="How can I help with your accounts today?")],
            )
        )

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        resolved_key = self.api_key or load_model_keys().get(self.agent_name)
        verified_agent = await verify_model_caller_key(
            resolved_key,
            revoked_cache=self._revoked_cache,
        )

        raw_messages = _extract_prompt_messages(llm_request)
        masked_messages = mask_messages(raw_messages)

        response = (
            self._handler(llm_request)
            if self._handler is not None
            else self._default_turn_response(llm_request)
        )

        tool_names: list[str] = []
        resp_texts: list[str] = []
        if response.content and response.content.parts:
            for p in response.content.parts:
                if p.function_call is not None and p.function_call.name:
                    tool_names.append(p.function_call.name)
                if p.text:
                    resp_texts.append(p.text)

        await log_model_call_to_records(
            request_id=self._request_id,
            conversation_id=self._conversation_id,
            agent=verified_agent,
            model_alias=self.model,
            model_upstream="scripted",
            prompt_messages=masked_messages,
            response_text="\n".join(resp_texts) if resp_texts else None,
            tool_calls=tool_names,
            status="success",
            records_client=self._records_client,
            records_url=self._records_url,
        )
        yield response
