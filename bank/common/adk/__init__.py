"""Google ADK runtime adapters isolated from framework-free `bank.common` contracts."""

from bank.common.adk.executor import AdkServicingAgentExecutor, build_adk_node_handler
from bank.common.adk.guardrails import (
    PAUSED_PREFIX,
    SAFE_REFUSAL_TEXT,
    TOMBSTONE_TEXT,
    PromptInjectionGuardPlugin,
    detect_prompt_injection,
)
from bank.common.adk.llm import (
    DEFAULT_MODEL_ALIAS,
    LlmClientCloser,
    build_litellm_model,
    close_litellm_model,
    get_active_litellm_metadata,
    litellm_call_context,
)

__all__ = [
    "DEFAULT_MODEL_ALIAS",
    "PAUSED_PREFIX",
    "SAFE_REFUSAL_TEXT",
    "TOMBSTONE_TEXT",
    "AdkServicingAgentExecutor",
    "LlmClientCloser",
    "PromptInjectionGuardPlugin",
    "build_adk_node_handler",
    "build_litellm_model",
    "close_litellm_model",
    "detect_prompt_injection",
    "get_active_litellm_metadata",
    "litellm_call_context",
]
