"""Shared `LiteLlm` model helper for `orchestrator` and `address_change` (`ADR-006`)."""

from __future__ import annotations

import os
from typing import Any

import httpx
import openai
from google.adk.models.lite_llm import LiteLlm

from bank.common.clients import ControlPlaneClient, RecordsClient
from bank.common.ids import build_litellm_metadata_header
from bank.common.keys import MissingKeyMaterialError, load_model_keys
from model_gateway.litellm_provider import get_litellm_proxy_app

DEFAULT_MODEL_ALIAS = "fs-default"
DEFAULT_MODEL_GATEWAY_URL = "http://localhost:4000/v1"


def _make_openai_client(
    *,
    api_key: str,
    gateway_url: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
) -> tuple[str, openai.AsyncOpenAI]:
    explicit_url = gateway_url or os.getenv("FS_MODEL_GATEWAY_URL")
    if explicit_url:
        base_url = explicit_url.rstrip("/")
        http_client = httpx.AsyncClient(
            base_url=base_url,
            timeout=30.0,
            trust_env=False,
        )
        return base_url, openai.AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=http_client,
        )

    asgi_app = get_litellm_proxy_app(
        records_client=records_client,
        control_plane_client=control_plane_client,
    )
    asgi_base = "http://model-gateway/v1"
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_app),
        base_url=asgi_base,
        timeout=30.0,
    )
    return DEFAULT_MODEL_GATEWAY_URL, openai.AsyncOpenAI(
        api_key=api_key,
        base_url=asgi_base,
        http_client=http_client,
    )


def build_litellm_model(
    agent_name: str,
    *,
    model_alias: str | None = None,
    gateway_url: str | None = None,
    api_key: str | None = None,
    request_id: str | None = None,
    conversation_id: str | None = None,
    records_client: RecordsClient | httpx.AsyncClient | None = None,
    control_plane_client: ControlPlaneClient | httpx.AsyncClient | None = None,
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

    base_url, oai_client = _make_openai_client(
        api_key=resolved_key,
        gateway_url=gateway_url,
        records_client=records_client,
        control_plane_client=control_plane_client,
    )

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
        "client": oai_client,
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
