"""Shared Google ADK `LiteLlm` adapter for `orchestrator` and `address_change` (`ADR-006`)."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import httpx

from bank.common.ids import HEADER_LITELLM_METADATA, build_litellm_metadata_header
from bank.common.keys import MissingKeyMaterialError, load_model_keys

if TYPE_CHECKING:
    import openai
    from google.adk.models.lite_llm import LiteLlm

DEFAULT_MODEL_ALIAS = "fs-default"

_ACTIVE_CALL_META: ContextVar[dict[str, str] | None] = ContextVar(
    "fs_litellm_call_meta", default=None
)


def get_active_litellm_metadata() -> dict[str, str]:
    """Return the active per-call `(request_id, conversation_id, agent)` metadata, if bound."""
    raw_hdrs = _ACTIVE_CALL_META.get()
    if not raw_hdrs or HEADER_LITELLM_METADATA not in raw_hdrs:
        return {}
    try:
        parsed = json.loads(raw_hdrs[HEADER_LITELLM_METADATA])
    except json.JSONDecodeError:
        return {}
    return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}


@contextmanager
def litellm_call_context(
    *,
    agent_name: str,
    request_id: str,
    conversation_id: str,
) -> Iterator[None]:
    """Bind per-call `x-litellm-spend-logs-metadata` headers for the active async context."""
    hdr = build_litellm_metadata_header(
        request_id=request_id,
        conversation_id=conversation_id,
        agent=agent_name,
    )
    token = _ACTIVE_CALL_META.set(hdr)
    try:
        yield
    finally:
        _ACTIVE_CALL_META.reset(token)


class LlmClientCloser:
    """Lifespan adapter that closes the `httpx.AsyncClient` owned by a `LiteLlm` instance."""

    def __init__(self, llm: Any) -> None:
        self._llm = llm

    async def aclose(self) -> None:
        await close_litellm_model(self._llm)


async def close_litellm_model(llm: Any) -> None:
    """Close the underlying `httpx.AsyncClient` created by `build_litellm_model`, if present."""
    http_client = getattr(llm, "_fs_http_client", None)
    if isinstance(http_client, httpx.AsyncClient):
        await http_client.aclose()


def _make_openai_client(
    *,
    api_key: str,
    default_headers: dict[str, str],
    gateway_url: str | None = None,
    gateway_http_client: httpx.AsyncClient | None = None,
) -> tuple[str, httpx.AsyncClient, openai.AsyncOpenAI]:
    import openai

    async def _inject_call_metadata(request: httpx.Request) -> None:
        ctx_hdrs = _ACTIVE_CALL_META.get()
        if ctx_hdrs and HEADER_LITELLM_METADATA in ctx_hdrs:
            request.headers[HEADER_LITELLM_METADATA] = ctx_hdrs[HEADER_LITELLM_METADATA]
        elif HEADER_LITELLM_METADATA in default_headers and (
            HEADER_LITELLM_METADATA not in request.headers
        ):
            request.headers[HEADER_LITELLM_METADATA] = default_headers[HEADER_LITELLM_METADATA]

    if gateway_http_client is not None:
        raw_base = str(gateway_http_client.base_url).rstrip("/")
        base_url = raw_base if raw_base.endswith("/v1") else f"{raw_base}/v1"
        http_client = httpx.AsyncClient(
            transport=gateway_http_client._transport,
            base_url=base_url,
            timeout=30.0,
            event_hooks={"request": [_inject_call_metadata]},
        )
        return (
            base_url,
            http_client,
            openai.AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                http_client=http_client,
            ),
        )

    explicit_url = (gateway_url or os.getenv("FS_MODEL_GATEWAY_URL") or "").strip()
    if not explicit_url:
        msg = "FS_MODEL_GATEWAY_URL must be set at startup (no in-process model gateway fallback)."
        raise RuntimeError(msg)

    base_url = explicit_url.rstrip("/")
    http_client = httpx.AsyncClient(
        base_url=base_url,
        timeout=30.0,
        trust_env=False,
        event_hooks={"request": [_inject_call_metadata]},
    )
    return (
        base_url,
        http_client,
        openai.AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=http_client,
        ),
    )


def build_litellm_model(
    agent_name: str,
    *,
    model_alias: str | None = None,
    gateway_url: str | None = None,
    gateway_http_client: httpx.AsyncClient | None = None,
    api_key: str | None = None,
    request_id: str | None = None,
    conversation_id: str | None = None,
) -> LiteLlm:
    """Construct a Google ADK `LiteLlm` instance pointed at the Model Gateway (`ADR-006`)."""
    alias = model_alias or os.getenv("FS_MODEL", DEFAULT_MODEL_ALIAS)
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

    default_headers: dict[str, str] = {}
    if request_id and conversation_id:
        default_headers.update(
            build_litellm_metadata_header(
                request_id=request_id,
                conversation_id=conversation_id,
                agent=agent_name,
            )
        )

    base_url, http_client, oai_client = _make_openai_client(
        api_key=resolved_key,
        default_headers=default_headers,
        gateway_url=gateway_url,
        gateway_http_client=gateway_http_client,
    )

    from google.adk.models.lite_llm import LiteLlm

    llm = LiteLlm(
        model=f"openai/{alias}",
        api_base=base_url,
        api_key=resolved_key,
        client=oai_client,
    )
    object.__setattr__(llm, "_fs_http_client", http_client)
    return llm
