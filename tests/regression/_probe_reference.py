"""Reference end-to-end behavioural probe harness (not collected by pytest).

Real path exercised in-process (no ports, no network, no LLM credentials):
  Gateway FastAPI app -> CommandAgentExecutor (real ADK Runner, scripted fake LLM)
  -> specialist A2A Starlette apps (real SimpleAgentExecutor + execute()).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sys
import threading
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar

sys.dont_write_bytecode = True
os.environ.setdefault("FS_LOGS_DIR", "/tmp/fs-probe-logs")
os.environ.setdefault("OTEL_EXPORTER", "none")
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx  # noqa: E402
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.genai import types as gt  # noqa: E402

import agents.command.agent as cmd  # noqa: E402
from agents.address_change.server import AGENT_CARD as ADDR_CARD  # noqa: E402
from agents.address_change.server import app as addr_app  # noqa: E402
from agents.close_account.server import AGENT_CARD as CLOSE_CARD  # noqa: E402
from agents.close_account.server import app as close_app  # noqa: E402
from agents.command.discovery import AgentDiscovery  # noqa: E402
from agents.command.server import app as command_app  # noqa: E402
from agents.gateway.a2a_client import A2AClient  # noqa: E402
from agents.gateway.identity import IdentityResolver  # noqa: E402
from agents.gateway.response_router import ResponseRouter  # noqa: E402
from agents.gateway.server import app as gateway_app  # noqa: E402
from agents.mail_hold.server import AGENT_CARD as MAIL_CARD  # noqa: E402
from agents.mail_hold.server import app as mail_app  # noqa: E402
from agents.new_account.server import AGENT_CARD as ACCT_CARD  # noqa: E402
from agents.new_account.server import app as acct_app  # noqa: E402

logging.getLogger().setLevel(logging.ERROR)

SPECIALISTS: dict[int | None, Any] = {
    8201: addr_app,
    8202: mail_app,
    8203: acct_app,
    8204: close_app,
}
OUTBOUND: list[dict[str, Any]] = []
_pool = ThreadPoolExecutor(max_workers=4)


class BridgeTransport(httpx.BaseTransport):
    """Sync transport for the Command Agent's httpx.Client -> specialist ASGI apps."""

    def __init__(self, outbound: list[dict[str, Any]] | None = None) -> None:
        self._outbound = outbound if outbound is not None else OUTBOUND

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            asyncio.get_running_loop()
            on_loop_thread = True
        except RuntimeError:
            on_loop_thread = False
        body = json.loads(request.content)
        self._outbound.append(
            {
                "url": str(request.url),
                "payload": body["params"]["message"]["parts"][0]["data"],
                "called_on_event_loop_thread": on_loop_thread,
                "thread": threading.current_thread().name,
            }
        )
        app = SPECIALISTS[request.url.port]

        async def _call() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://x"
            ) as c:
                r = await c.post("/", content=request.content, headers=dict(request.headers))
                return httpx.Response(r.status_code, content=r.content, headers=r.headers)

        return _pool.submit(asyncio.run, _call()).result()


class ScriptedLlm(BaseLlm):
    model: str = "scripted-fake"
    handler: Any = None
    seen: ClassVar[list[list[str]]] = []

    async def generate_content_async(
        self, llm_request: Any, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        user_texts = [
            p.text
            for c in llm_request.contents
            if c.role == "user"
            for p in (c.parts or [])
            if p.text
        ]
        self.seen.append(user_texts)
        yield self.handler(llm_request)


def text(t: str) -> LlmResponse:
    return LlmResponse(content=gt.Content(role="model", parts=[gt.Part(text=t)]))


def call(name: str, args: dict[str, Any]) -> LlmResponse:
    return LlmResponse(
        content=gt.Content(
            role="model",
            parts=[gt.Part(function_call=gt.FunctionCall(name=name, args=args))],
        )
    )


def last_is_function_response(req: Any) -> bool:
    last = req.contents[-1]
    return any(p.function_response for p in (last.parts or []))


def build_seeded_discovery() -> AgentDiscovery:
    discovery = AgentDiscovery()
    for card in (ADDR_CARD, MAIL_CARD, ACCT_CARD, CLOSE_CARD):
        discovery._agents[card["name"]] = card
    return discovery


def fresh_gateway() -> httpx.AsyncClient:
    gateway_app.state.identity = IdentityResolver()
    gateway_app.state.router = ResponseRouter()
    gateway_app.state.a2a_client = A2AClient()
    gateway_app.state.http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=command_app),
        base_url="http://localhost:8100",
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway_app),
        base_url="http://gw",
    )


async def chat(
    gw: httpx.AsyncClient,
    text_: str,
    task_id: str | None = None,
    user: str = "session_jsmith",
) -> dict[str, Any]:
    r = await gw.post(
        "/message",
        json={
            "text": text_,
            "channel": "web",
            "channel_user_id": user,
            "task_id": task_id,
        },
    )
    res: dict[str, Any] = r.json()
    return res


async def form(
    gw: httpx.AsyncClient,
    workflow: str,
    data: dict[str, Any],
    user: str = "session_jsmith",
) -> dict[str, Any]:
    r = await gw.post(
        "/message",
        json={
            "text": "",
            "channel": "web",
            "channel_user_id": user,
            "input_mode": "form",
            "workflow_type": workflow,
            "form_data": data,
        },
    )
    res: dict[str, Any] = r.json()
    return res


def banner(title: str) -> None:
    print("\n" + "=" * 100 + f"\n{title}\n" + "=" * 100)


async def run_all_probes() -> None:
    real_client = httpx.Client
    cmd.httpx.Client = lambda *_a, **_k: real_client(transport=BridgeTransport())  # type: ignore[assignment,misc]
    llm = ScriptedLlm()
    cmd.root_agent.model = llm
    discovery = build_seeded_discovery()
    cmd._discovery = discovery

    banner("P1  Multi-turn memory: does turn 2 see turn 1?")
    llm.seen.clear()
    llm.handler = lambda _req: text("Sure - what is the new street address and effective date?")
    gw = fresh_gateway()
    r1 = await chat(gw, "I need to change my address")
    llm.handler = lambda _req: text("(turn-2 reply)")
    r2 = await chat(
        gw,
        "742 Evergreen Ter, Springfield, IL 62704, effective 2026-03-01",
        r1["task_id"],
    )
    print("turn2 same task:", r2.get("task_id") == r1.get("task_id"), "seen:", llm.seen[-1])

    banner("P2  Customer ID spoof via tool args")
    OUTBOUND.clear()
    llm.handler = lambda req: (
        text("done")
        if last_is_function_response(req)
        else call(
            "address_change",
            {
                "customer_id": "CUST002",
                "street": "1 Attacker Way",
                "city": "Gotham",
                "state": "NJ",
                "zip_code": "07001",
                "effective_date": "2026-03-01",
            },
        )
    )
    gw = fresh_gateway()
    await chat(gw, "Update address for CUST002")
    tool = next(t for t in cmd.build_agent_tools(discovery) if t.__name__ == "address_change")
    print("tool sig:", inspect.signature(tool), "outbound:", OUTBOUND[-1]["payload"])


if __name__ == "__main__":
    asyncio.run(run_all_probes())
