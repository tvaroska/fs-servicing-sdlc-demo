"""Lightweight FastAPI OpenAI-compatible Model Gateway (`:4000`) for non-Docker local runs.

In `docker-compose.yaml`, `model-gateway` runs the full `ghcr.io/berriai/litellm` proxy
with `config.yaml`, `custom_auth.py`, `records_logger.py`, and `litellm_provider.py`.
For local process runs (`scripts/run_all.sh` and `scripts/capture_screenshots.py`) where
`litellm[proxy]` extras are not installed in the base venv, this FastAPI wrapper exposes
the identical `/v1/chat/completions` and `/health/liveliness` HTTP surface backed by the
exact same `verify_model_caller_key`, `mask_messages`, `litellm.acompletion`, and
`log_model_call_to_records` pipeline.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

import httpx
import litellm
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from model_gateway.custom_auth import ModelAuthError, RevokedKeyCache, verify_model_caller_key
from model_gateway.litellm_provider import register_scripted_provider
from model_gateway.masking import mask_messages
from model_gateway.records_logger import log_model_call_to_records, parse_litellm_metadata_header

PORT = 4000


def create_model_gateway_app(
    *,
    upstream_model: str | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    control_plane_url: str | None = None,
    records_client: httpx.AsyncClient | None = None,
    records_url: str | None = None,
) -> FastAPI:
    register_scripted_provider()
    app = FastAPI(title="Springfield Savings Model Gateway", docs_url=None, redoc_url=None)
    revoked_cache = RevokedKeyCache(
        control_plane_client=control_plane_client,
        control_plane_url=control_plane_url,
    )

    @app.get("/health")
    @app.get("/health/liveliness")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "model_gateway"}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> JSONResponse:
        auth_header = request.headers.get("authorization") or request.headers.get("x-api-key")
        try:
            agent_name = await verify_model_caller_key(
                auth_header,
                revoked_cache=revoked_cache,
            )
        except ModelAuthError as exc:
            code = 403 if exc.code == "revoked_model_key" else 401
            return JSONResponse(
                status_code=code,
                content={"error": {"message": exc.message, "code": exc.code}},
            )

        body = await request.json()
        raw_msgs = body.get("messages") or []
        dict_msgs = [dict(m) for m in raw_msgs if isinstance(m, Mapping)]
        masked_msgs = mask_messages(dict_msgs)

        hdr_meta = parse_litellm_metadata_header(dict(request.headers))
        request_id = str(hdr_meta.get("request_id") or "req_gw")
        conversation_id = str(hdr_meta.get("conversation_id") or "conv_gw")
        model_alias = str(body.get("model") or "fs-default").removeprefix("openai/")
        target_upstream = (
            upstream_model
            or os.getenv("FS_MODEL_UPSTREAM")
            or os.getenv("FS_UPSTREAM_MODEL")
            or "scripted/fs-default"
        )
        upstream_label = target_upstream.split("/", 1)[0]

        extra_kwargs: dict[str, Any] = {}
        if body.get("tools"):
            extra_kwargs["tools"] = body["tools"]
        if body.get("tool_choice") is not None:
            extra_kwargs["tool_choice"] = body["tool_choice"]

        resp = await litellm.acompletion(
            model=target_upstream,
            messages=masked_msgs,
            **extra_kwargs,
        )
        resp_dict: dict[str, Any] = (
            resp.model_dump() if hasattr(resp, "model_dump") else dict(resp)
        )

        # Extract response text & tool names for records logging
        resp_text: str | None = None
        tool_names: list[str] = []
        choices = resp_dict.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            if msg.get("content"):
                resp_text = str(msg["content"])
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if fn.get("name"):
                    tool_names.append(str(fn["name"]))

        await log_model_call_to_records(
            request_id=request_id,
            conversation_id=conversation_id,
            agent=agent_name,
            model_alias=model_alias,
            model_upstream=upstream_label,
            prompt_messages=masked_msgs,
            response_text=resp_text,
            tool_calls=tool_names,
            status="success",
            records_client=records_client,
            records_url=records_url,
        )
        return JSONResponse(status_code=200, content=resp_dict)

    return app


app = create_model_gateway_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "model_gateway.server:app",
        host="0.0.0.0",  # noqa: S104
        port=int(os.getenv("PORT", str(PORT))),
    )
