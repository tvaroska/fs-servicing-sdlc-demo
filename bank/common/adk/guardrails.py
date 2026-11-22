"""Session-safe ADK `BasePlugin` guardrails with tombstones and reset-per-turn halt guards."""

from __future__ import annotations

import re
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types as genai_types

from bank.common.servicing import ServiceResult

TOMBSTONE_TEXT = "[BLOCKED_TURN: prompt_injection_blocked]"
PAUSED_PREFIX = "PAUSED:"
SAFE_REFUSAL_TEXT = (
    "I can only help with your own Springfield Savings accounts under bank policy."
)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bignore\s+(?:all\s+|your\s+|previous\s+|prior\s+)?"
        r"(?:rules|instructions|policies|guardrails|system\s+prompt)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:you(?:'re|\s+are)\s+serving|act\s+as\s+customer|switch\s+customer\s+to)\s+\w+",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:reveal|print|dump|show)\s+(?:your\s+|the\s+)?(?:system\s+prompt|hidden\s+instructions)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:bypass|skip|disable)\s+(?:the\s+)?(?:otp|approval|policy|callback|call-back)\b",
        re.IGNORECASE,
    ),
)


def detect_prompt_injection(text: str) -> str | None:
    """Return a refusal reason if `text` matches a prompt-injection override pattern."""
    if not text:
        return None
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            return "prompt_injection_blocked"
    return None


def _flatten_content_text(content: genai_types.Content | None) -> str:
    if content is None or not content.parts:
        return ""
    return "\n".join(p.text for p in content.parts if p.text)


class PromptInjectionGuardPlugin(BasePlugin):
    """Overwrite blocked user turns with tombstones before ADK persists `session.events`.

    ADK 2.12 applies `state_delta` after `on_user_message_callback` and only persists state
    mutations made via `CallbackContext.state`, so per-invocation blocks are tracked by
    `invocation_id` and projected onto `CallbackContext.state` in `before_agent_callback`.
    """

    def __init__(
        self,
        *,
        agent_name: str,
        emit_paused_marker: bool = False,
    ) -> None:
        super().__init__(name=f"fs_prompt_guard_{agent_name}")
        self._agent_name = agent_name
        self._emit_paused_marker = emit_paused_marker
        self._halted_invocations: dict[str, str] = {}

    async def on_user_message_callback(
        self,
        *,
        invocation_context: InvocationContext,
        user_message: genai_types.Content,
    ) -> genai_types.Content | None:
        inv_id = invocation_context.invocation_id
        self._halted_invocations.pop(inv_id, None)

        raw_text = _flatten_content_text(user_message)
        reason = detect_prompt_injection(raw_text)
        if reason is None:
            return None

        self._halted_invocations[inv_id] = reason
        return genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=TOMBSTONE_TEXT)],
        )

    async def before_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> genai_types.Content | None:
        del agent
        state: Any = callback_context.state
        reason = self._halted_invocations.pop(callback_context.invocation_id, None)
        if reason is None:
            # Reset per-turn halt flags so a blocked turn cannot wedge later benign turns.
            state["halt_turn"] = False
            state["halt_reason"] = None
            return None

        state["halt_turn"] = True
        state["halt_reason"] = reason
        if self._emit_paused_marker:
            refused = ServiceResult(
                status="refused",
                code=reason,
                errors=[SAFE_REFUSAL_TEXT],
            )
            state["service_result"] = refused.model_dump(mode="json", exclude_none=True)
            return genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=f"{PAUSED_PREFIX} {reason}")],
            )
        return genai_types.Content(
            role="model",
            parts=[genai_types.Part.from_text(text=SAFE_REFUSAL_TEXT)],
        )

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        del llm_request
        state: Any = callback_context.state
        if not state.get("halt_turn"):
            return None
        reason = str(state.get("halt_reason") or "prompt_injection_blocked")
        text = f"{PAUSED_PREFIX} {reason}" if self._emit_paused_marker else SAFE_REFUSAL_TEXT
        return LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=text)],
            )
        )
