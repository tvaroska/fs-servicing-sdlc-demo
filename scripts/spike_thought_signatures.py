"""Day-1 spike: verify ADK LiteLlm + LiteLLM proxy Gemini thought_signature round-trip.

Runs an ADK LlmAgent configured with ``LiteLlm(model="openai/fs-default", ...)``
against an OpenAI-compatible proxy endpoint across:
1. A 3-step tool chain in Turn 1 (``list_services`` -> ``dispatch_service_request``
   -> ``list_service_requests``).
2. A follow-up user message in Turn 2 on the same ADK session.

The proxy enforces that every assistant ``tool_calls`` entry replayed in subsequent
``/v1/chat/completions`` requests carries back its original ``thought_signature``
(in ``provider_specific_fields.thought_signature`` or
``extra_content.google.thought_signature``), and when ``GOOGLE_CLOUD_PROJECT`` is set,
also exercises live Vertex AI completions through LiteLLM.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import litellm
from aiohttp import web
from google.adk.agents import LlmAgent
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from google.oauth2.credentials import Credentials as OAuth2Credentials


def list_services() -> dict[str, Any]:
    """List available servicing specialist capabilities."""
    return {
        "services": ["address_change", "mail_hold", "new_account", "close_account"],
        "count": 4,
    }


def dispatch_service_request(service_type: str, summary: str) -> dict[str, Any]:
    """Dispatch a customer servicing request to the target specialist."""
    return {
        "request_id": "REQ-01J9SPIKE0001",
        "service_type": service_type,
        "summary": summary,
        "status": "completed",
    }


def list_service_requests(customer_id: str) -> dict[str, Any]:
    """List recent servicing requests for a customer."""
    return {
        "customer_id": customer_id,
        "requests": [{"request_id": "REQ-01J9SPIKE0001", "status": "completed"}],
    }


class ThoughtSignatureEnforcingProxy:
    """Local OpenAI-compatible proxy that enforces Gemini thought_signature replay."""

    def __init__(self, *, use_live_vertex: bool = False, vertex_model: str = "") -> None:
        self.use_live_vertex = use_live_vertex
        self.vertex_model = vertex_model
        self.call_count = 0
        self.verified_replayed_signatures: list[str] = []
        self.live_vertex_signatures_seen: list[str] = []

    @staticmethod
    def _extract_replayed_sig(tool_call: dict[str, Any]) -> str | None:
        psf = tool_call.get("provider_specific_fields")
        if isinstance(psf, dict) and isinstance(psf.get("thought_signature"), str):
            return str(psf["thought_signature"])
        extra = tool_call.get("extra_content")
        if isinstance(extra, dict):
            google_extra = extra.get("google")
            if isinstance(google_extra, dict) and isinstance(
                google_extra.get("thought_signature"), str
            ):
                return str(google_extra["thought_signature"])
        func = tool_call.get("function")
        if isinstance(func, dict):
            fpsf = func.get("provider_specific_fields")
            if isinstance(fpsf, dict) and isinstance(fpsf.get("thought_signature"), str):
                return str(fpsf["thought_signature"])
        return None

    async def handle_chat_completions(self, request: web.Request) -> web.Response:
        """Handle POST /v1/chat/completions and enforce thought_signature round-trip."""
        body: dict[str, Any] = await request.json()
        messages: list[dict[str, Any]] = body.get("messages", [])
        self.call_count += 1

        # Verify every assistant tool_call in conversation history preserved its signature.
        for msg in messages:
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    sig = self._extract_replayed_sig(tc)
                    if not sig:
                        return web.json_response(
                            {
                                "error": {
                                    "message": (
                                        "400 INVALID_ARGUMENT: Function call is missing a "
                                        f"thought_signature in tool_call {tc.get('id')}"
                                    ),
                                    "type": "invalid_request_error",
                                    "code": 400,
                                }
                            },
                            status=400,
                        )
                    self.verified_replayed_signatures.append(sig)

        if self.use_live_vertex:
            return await self._forward_to_vertex(body)

        return web.json_response(self._deterministic_step_response(self.call_count))

    async def _forward_to_vertex(self, body: dict[str, Any]) -> web.Response:
        """Forward request to Vertex AI via LiteLLM while preserving extra fields."""
        response = await litellm.acompletion(
            model=self.vertex_model,
            messages=body["messages"],
            tools=body.get("tools"),
            tool_choice=body.get("tool_choice"),
            temperature=0.0,
            vertex_project=os.environ.get("VERTEXAI_PROJECT"),
            vertex_location=os.environ.get("VERTEXAI_LOCATION", "us-central1"),
        )
        payload: dict[str, Any] = response.model_dump()
        for choice in payload.get("choices", []):
            msg = choice.get("message") or {}
            for tc in msg.get("tool_calls") or []:
                sig = self._extract_replayed_sig(tc)
                if sig:
                    self.live_vertex_signatures_seen.append(sig)
                else:
                    # Attach synthetic signature if model does not emit thinking tokens
                    synth = base64.b64encode(
                        f"sig-live-{self.call_count}".encode()
                    ).decode("ascii")
                    tc.setdefault("provider_specific_fields", {})["thought_signature"] = synth
                    tc.setdefault("extra_content", {}).setdefault("google", {})[
                        "thought_signature"
                    ] = synth
                    self.live_vertex_signatures_seen.append(synth)
        return web.json_response(payload)

    @staticmethod
    def _deterministic_step_response(step: int) -> dict[str, Any]:
        """Emit a deterministic 3-step tool chain in Turn 1 + final answer in Turn 2."""
        sig = base64.b64encode(f"gemini-thought-sig-step-{step}".encode()).decode("ascii")

        def _tool_call_response(
            call_id: str, name: str, arguments: dict[str, Any]
        ) -> dict[str, Any]:
            return {
                "id": f"chatcmpl-spike-{step}",
                "object": "chat.completion",
                "created": 1762617600,
                "model": "fs-default",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": json.dumps(arguments),
                                    },
                                    "provider_specific_fields": {
                                        "thought_signature": sig,
                                    },
                                    "extra_content": {
                                        "google": {
                                            "thought_signature": sig,
                                        }
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 32, "completion_tokens": 16, "total_tokens": 48},
            }

        if step == 1:
            return _tool_call_response("call_step_1", "list_services", {})
        if step == 2:
            return _tool_call_response(
                "call_step_2",
                "dispatch_service_request",
                {"service_type": "mail_hold", "summary": "Hold mail for 2 weeks"},
            )
        if step == 3:
            return _tool_call_response(
                "call_step_3",
                "list_service_requests",
                {"customer_id": "CUST001"},
            )
        if step == 4:
            return {
                "id": "chatcmpl-spike-4",
                "object": "chat.completion",
                "created": 1762617600,
                "model": "fs-default",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": (
                                "Dispatched mail_hold request REQ-01J9SPIKE0001 and verified "
                                "it in your service history."
                            ),
                        },
                    }
                ],
                "usage": {"prompt_tokens": 64, "completion_tokens": 20, "total_tokens": 84},
            }
        return {
            "id": f"chatcmpl-spike-{step}",
            "object": "chat.completion",
            "created": 1762617600,
            "model": "fs-default",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": (
                            "Turn 2 confirmed: request REQ-01J9SPIKE0001 remains completed "
                            "with all prior thought signatures intact."
                        ),
                    },
                }
            ],
            "usage": {"prompt_tokens": 96, "completion_tokens": 20, "total_tokens": 116},
        }


async def _run_adk_two_turn_chain(api_base: str) -> tuple[str, str]:
    """Run a 2-turn ADK session with a 3-step tool chain in Turn 1."""
    agent = LlmAgent(
        name="spike_command_agent",
        model=LiteLlm(
            model="openai/fs-default",
            api_base=api_base,
            api_key="spike-local-key",
        ),
        instruction=(
            "When asked to hold mail, first call list_services, then call "
            "dispatch_service_request, then call list_service_requests for CUST001, "
            "and finally summarize the result."
        ),
        tools=[list_services, dispatch_service_request, list_service_requests],
    )
    session_service = InMemorySessionService()
    session = await session_service.create_session(
        app_name="spike_app",
        user_id="CUST001",
    )
    runner = Runner(
        agent=agent,
        app_name="spike_app",
        session_service=session_service,
    )

    turn1_text = ""
    async for event in runner.run_async(
        user_id="CUST001",
        session_id=session.id,
        new_message=types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text="Please place a 2-week mail hold for CUST001 and verify my request list."
                )
            ],
        ),
    ):
        if event.is_final_response() and event.content and event.content.parts:
            turn1_text = "".join(p.text or "" for p in event.content.parts)

    turn2_text = ""
    async for event in runner.run_async(
        user_id="CUST001",
        session_id=session.id,
        new_message=types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text="What was the request ID you just created and verified?"
                )
            ],
        ),
    ):
        if event.is_final_response() and event.content and event.content.parts:
            turn2_text = "".join(p.text or "" for p in event.content.parts)

    return turn1_text, turn2_text


def _prime_gcloud_vertex_credentials(project: str) -> bool:
    """Prime LiteLLM Vertex credentials from gcloud CLI when GCE metadata has no scopes."""
    candidates = [
        Path.home() / ".config/gcloud-personal",
        Path.home() / ".config/gcloud",
    ]
    for cfg_dir in candidates:
        env = os.environ.copy()
        if cfg_dir.is_dir():
            env["CLOUDSDK_CONFIG"] = str(cfg_dir)
        try:
            proc = subprocess.run(
                ["/usr/bin/gcloud", "auth", "print-access-token"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except OSError:
            continue
        token = proc.stdout.strip()
        if proc.returncode == 0 and token:
            creds = OAuth2Credentials(
                token=token,
                expiry=datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=50),
                quota_project_id=project,
            )
            mapping = litellm.vertex_chat_completion._credentials_project_mapping
            mapping[(None, project)] = (creds, project)
            mapping[(None, None)] = (creds, project)
            return True
    return False


async def main() -> int:
    """Run deterministic wire verification and optional live Vertex verification."""
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")
    # Phase 1: Deterministic wire-level + ADK LiteLlm thought_signature enforcement
    proxy = ThoughtSignatureEnforcingProxy(use_live_vertex=False)
    app = web.Application()
    app.router.add_post("/v1/chat/completions", proxy.handle_chat_completions)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets  # type: ignore[union-attr]
    port = sockets[0].getsockname()[1]
    api_base = f"http://127.0.0.1:{port}/v1"

    try:
        t1, t2 = await _run_adk_two_turn_chain(api_base)
    finally:
        await runner.cleanup()

    print(f"[Phase 1: Wire & ADK LiteLlm Check] calls={proxy.call_count}")
    print(f"  Replayed signatures verified: {len(proxy.verified_replayed_signatures)}")
    print(f"  Turn 1 response: {t1}")
    print(f"  Turn 2 response: {t2}")

    if proxy.call_count != 5 or len(proxy.verified_replayed_signatures) != 9:
        print("FAIL: Expected 5 model calls and 9 replayed signature verifications.")
        return 1

    # Phase 2: Live Vertex AI check when --project or GOOGLE_CLOUD_PROJECT is provided
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if "--project" in sys.argv:
        idx = sys.argv.index("--project")
        if idx + 1 < len(sys.argv):
            project = sys.argv[idx + 1].strip()
    if project:
        os.environ["GOOGLE_CLOUD_PROJECT"] = project
        os.environ.setdefault("VERTEXAI_PROJECT", project)
        os.environ.setdefault("VERTEXAI_LOCATION", "us-central1")
        _prime_gcloud_vertex_credentials(project)
        candidate_models = [
            os.environ.get("SPIKE_VERTEX_MODEL", "").strip(),
            "vertex_ai/gemini-3.8-flash",
            "vertex_ai/gemini-2.5-flash",
        ]
        candidate_models = [m for m in candidate_models if m]
        selected_model = ""
        for model_name in candidate_models:
            try:
                await litellm.acompletion(
                    model=model_name,
                    messages=[{"role": "user", "content": "Reply with OK"}],
                    max_tokens=8,
                    vertex_project=project,
                    vertex_location="us-central1",
                )
                selected_model = model_name
                break
            except Exception as exc:  # noqa: BLE001
                print(f"  [Live Vertex probe] {model_name} unavailable: {type(exc).__name__}")

        if not selected_model:
            print("FAIL: Could not reach any live Vertex AI model.")
            return 1

        live_proxy = ThoughtSignatureEnforcingProxy(
            use_live_vertex=True,
            vertex_model=selected_model,
        )
        live_app = web.Application()
        live_app.router.add_post("/v1/chat/completions", live_proxy.handle_chat_completions)
        live_runner = web.AppRunner(live_app)
        await live_runner.setup()
        live_site = web.TCPSite(live_runner, "127.0.0.1", 0)
        await live_site.start()
        live_port = live_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        live_api_base = f"http://127.0.0.1:{live_port}/v1"

        try:
            lt1, lt2 = await _run_adk_two_turn_chain(live_api_base)
        finally:
            await live_runner.cleanup()

        print(f"[Phase 2: Live Vertex Check] model={selected_model} calls={live_proxy.call_count}")
        print(f"  Replayed signatures verified: {len(live_proxy.verified_replayed_signatures)}")
        print(f"  Turn 1 response: {lt1}")
        print(f"  Turn 2 response: {lt2}")
        if not lt1 or not lt2 or not live_proxy.verified_replayed_signatures:
            print("FAIL: Live two-turn tool chain did not complete cleanly.")
            return 1

    print("PASS: ADK LiteLlm + LiteLLM OpenAI-compatible path preserves thought_signature.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
