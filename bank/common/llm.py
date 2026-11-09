"""Shared `LiteLlm` model helper for `orchestrator` and `address_change` (`ADR-006`)."""

from __future__ import annotations

import os
from typing import Any

from google.adk.models.lite_llm import LiteLlm

from bank.common.ids import build_litellm_metadata_header
from bank.common.keys import MissingKeyMaterialError, load_model_keys

DEFAULT_MODEL_ALIAS = "fs-default"
DEFAULT_MODEL_GATEWAY_URL = "http://localhost:4000/v1"


def build_litellm_model(
    agent_name: str,
    *,
    model_alias: str | None = None,
    gateway_url: str | None = None,
    api_key: str | None = None,
    request_id: str | None = None,
    conversation_id: str | None = None,
) -> LiteLlm:
    """Construct a Google ADK `LiteLlm` instance pointed at the Model Gateway (`ADR-006`)."""
    alias = model_alias or os.getenv("FS_MODEL", DEFAULT_MODEL_ALIAS)
    base_url = gateway_url or os.getenv("FS_MODEL_GATEWAY_URL", DEFAULT_MODEL_GATEWAY_URL)
    resolved_key = api_key or os.getenv("FS_MODEL_GATEWAY_KEY")
    if not resolved_key:
        model_keys = load_model_keys()
        if agent_name not in model_keys:
            msg = (
                f"Model key for {agent_name!r} is missing from model_keys.yaml. "
                "Run `python scripts/gen_keys.py`."
            )
            raise MissingKeyMaterialError(msg)
        resolved_key = model_keys[agent_name]

    extra_headers: dict[str, str] = {}
    if request_id and conversation_id:
        extra_headers.update(
            build_litellm_metadata_header(
                request_id=request_id,
                conversation_id=conversation_id,
                agent=agent_name,
            )
        )

    kwargs: dict[str, object] = {
        "api_base": base_url,
        "api_key": resolved_key,
    }
    if extra_headers:
        kwargs["extra_headers"] = extra_headers

    return LiteLlm(model=f"openai/{alias}", **kwargs)


def set_litellm_context(
    llm: Any,
    *,
    agent_name: str,
    request_id: str,
    conversation_id: str,
) -> None:
    """Attach per-turn `x-litellm-spend-logs-metadata` headers to an ADK `LiteLlm` instance."""
    if isinstance(llm, LiteLlm):
        extra = dict(getattr(llm, "_additional_args", {}) or {})
        hdrs = dict(extra.get("extra_headers") or {})
        hdrs.update(
            build_litellm_metadata_header(
                request_id=request_id,
                conversation_id=conversation_id,
                agent=agent_name,
            )
        )
        extra["extra_headers"] = hdrs
        llm._additional_args = extra
