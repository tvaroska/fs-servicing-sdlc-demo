"""Scripted model provider and ASGI proxy for offline deterministic testing (Build Plan §3.4)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types
from pydantic import Field, PrivateAttr

from bank.common.keys import REPO_ROOT, load_model_keys
from bank.control_plane.store import ControlPlaneStore
from bank.records.store import RecordsStore
from model_gateway.custom_auth import (
    ModelAuthError,
    RevokedKeyCache,
    verify_model_caller_key,
)
from model_gateway.masking import mask_messages, mask_text
from model_gateway.records_logger import (
    log_model_call_to_records,
    parse_litellm_metadata_header,
)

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
    """ADK `BaseLlm` enforcing Model Gateway auth, PII masking, and `records` logging."""

    model: str = "fs-default"
    agent_name: str = Field(default="orchestrator")
    api_key: str | None = Field(default=None)

    _handler: Callable[[LlmRequest], LlmResponse] | None = PrivateAttr(default=None)
    _turns: list[dict[str, Any]] = PrivateAttr(default_factory=list)
    _records_store: RecordsStore | None = PrivateAttr(default=None)
    _records_client: httpx.AsyncClient | None = PrivateAttr(default=None)
    _records_url: str | None = PrivateAttr(default=None)
    _revoked_cache: RevokedKeyCache | None = PrivateAttr(default=None)
    _control_plane_store: ControlPlaneStore | None = PrivateAttr(default=None)
    _request_id: str = PrivateAttr(default="req_scripted")
    _conversation_id: str = PrivateAttr(default="conv_scripted")

    def __init__(
        self,
        *,
        agent_name: str = "orchestrator",
        api_key: str | None = None,
        handler: Callable[[LlmRequest], LlmResponse] | None = None,
        script_path: Path | None = None,
        records_store: RecordsStore | None = None,
        records_client: httpx.AsyncClient | None = None,
        records_url: str | None = None,
        control_plane_store: ControlPlaneStore | None = None,
        revoked_cache: RevokedKeyCache | None = None,
    ) -> None:
        super().__init__(model="fs-default")
        self.agent_name = agent_name
        self.api_key = api_key
        self._handler = handler
        self._turns = load_scripted_turns(script_path)
        self._records_store = records_store
        self._records_client = records_client
        self._records_url = records_url
        self._control_plane_store = control_plane_store
        self._revoked_cache = revoked_cache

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
        # If the last event in contents is a FunctionResponse, summarize its result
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

        if last_fn_resp is not None:
            reply_msg = str(
                last_fn_resp.get("message")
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

        last_user = user_texts[-1] if user_texts else ""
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
            control_plane_store=self._control_plane_store,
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
            records_store=self._records_store,
            records_client=self._records_client,
            records_url=self._records_url,
        )
        yield response


def create_model_gateway_app(
    *,
    records_store: RecordsStore | None = None,
    records_client: httpx.AsyncClient | None = None,
    records_url: str | None = None,
    control_plane_store: ControlPlaneStore | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
) -> FastAPI:
    """Create an OpenAI-compatible `/v1/chat/completions` FastAPI app for the Model Gateway."""
    app = FastAPI(title="Springfield Savings — Model Gateway", version="1.0.0")
    revoked_cache = RevokedKeyCache(
        control_plane_store=control_plane_store,
        control_plane_client=control_plane_client,
        control_plane_url=control_plane_url,
    )
    turns = load_scripted_turns()

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "model_gateway"}

    @app.post("/v1/chat/completions")
    async def chat_completions(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        try:
            agent_name = await verify_model_caller_key(
                authorization,
                revoked_cache=revoked_cache,
            )
        except ModelAuthError as exc:
            return JSONResponse(
                status_code=401 if exc.code != "revoked_model_key" else 403,
                content={"error": {"code": exc.code, "message": exc.message}},
            )

        body = await request.json()
        raw_messages = list(body.get("messages") or [])
        masked_msgs = mask_messages(raw_messages)
        meta_hdr = parse_litellm_metadata_header(dict(request.headers))
        req_id = meta_hdr.get("request_id", "req_gw")
        conv_id = meta_hdr.get("conversation_id", "conv_gw")

        combined_text = "\n".join(str(m.get("content") or "") for m in masked_msgs)
        reply_text = "How can I help with your accounts today?"
        tool_calls_out: list[dict[str, Any]] = []
        tool_names: list[str] = []
        for turn in turns:
            needle = str(turn.get("match_substring") or "")
            if needle and needle.lower() in combined_text.lower():
                if turn.get("response_text"):
                    reply_text = mask_text(str(turn["response_text"]))
                for idx, tc in enumerate(turn.get("tool_calls") or []):
                    tool_names.append(str(tc["name"]))
                    import json

                    tool_calls_out.append(
                        {
                            "id": f"call_{idx + 1}",
                            "type": "function",
                            "function": {
                                "name": str(tc["name"]),
                                "arguments": json.dumps(tc.get("args") or {}),
                            },
                        }
                    )
                break

        await log_model_call_to_records(
            request_id=req_id,
            conversation_id=conv_id,
            agent=agent_name,
            model_alias=str(body.get("model") or "fs-default"),
            model_upstream="scripted",
            prompt_messages=masked_msgs,
            response_text=reply_text if not tool_calls_out else None,
            tool_calls=tool_names,
            status="success",
            records_store=records_store,
            records_client=records_client,
            records_url=records_url,
        )
        msg_obj: dict[str, Any] = {"role": "assistant", "content": reply_text}
        if tool_calls_out:
            msg_obj["content"] = None
            msg_obj["tool_calls"] = tool_calls_out
        return {
            "id": "chatcmpl_scripted",
            "object": "chat.completion",
            "model": str(body.get("model") or "fs-default"),
            "choices": [{"index": 0, "message": msg_obj, "finish_reason": "stop"}],
        }

    return app
