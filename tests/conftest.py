"""Shared test fixtures, scripted LLM probes, and multi-service ASGI stack for A2A v1.0 tests."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types
from pydantic import PrivateAttr

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient, RecordsClient
from bank.common.identity import Role, issue_identity_token
from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import (
    REPO_ROOT,
    load_agent_keys,
    load_egress_keys,
    load_service_keys,
    write_all_keys,
)
from bank.common.store import InMemoryBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from model_gateway.litellm_provider import get_litellm_proxy_app
from scripts.register_agents import register_all_internal_agents
from specialists.address_change.server import create_address_change_app
from specialists.close_account.server import create_close_account_app
from specialists.mail_hold.server import create_mail_hold_app
from specialists.open_account.server import create_open_account_app
from vendor.phone_simulator.server import create_phone_simulator_app

A2A_HEADERS = {"A2A-Version": "1.0"}

_SESSION_SECRETS_DIR = Path(tempfile.mkdtemp(prefix="fs_secrets_"))
_SESSION_LOGS_DIR = Path(tempfile.mkdtemp(prefix="fs_logs_"))
write_all_keys(_SESSION_SECRETS_DIR)
os.environ["FS_SECRETS_DIR"] = str(_SESSION_SECRETS_DIR)
os.environ.setdefault("FS_LOGS_DIR", str(_SESSION_LOGS_DIR))
os.environ.setdefault("FS_MODEL_UPSTREAM", "scripted/fs-default")
os.environ.setdefault("FS_MODEL_LOCATION", "us-central1")
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
atexit.register(shutil.rmtree, _SESSION_SECRETS_DIR, ignore_errors=True)
atexit.register(shutil.rmtree, _SESSION_LOGS_DIR, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _session_secrets_dir() -> str:
    """Return the session-scoped temporary secrets directory (`FS_SECRETS_DIR`)."""
    os.environ["FS_SECRETS_DIR"] = str(_SESSION_SECRETS_DIR)
    return str(_SESSION_SECRETS_DIR)


def customer_headers(customer_id: str = "CUST001") -> dict[str, str]:
    """Return HTTP headers containing a signed customer identity token."""
    return {HEADER_IDENTITY: issue_identity_token(sub=customer_id, role="customer")}


def staff_headers(staff_id: str, role: Role) -> dict[str, str]:
    """Return HTTP headers containing a signed staff/auditor identity token."""
    return {HEADER_IDENTITY: issue_identity_token(sub=staff_id, role=role)}


def service_headers(service_name: str = "orchestrator") -> dict[str, str]:
    """Return HTTP headers containing a pre-shared internal service key."""
    keys = load_service_keys()
    return {HEADER_SERVICE_KEY: keys.get(service_name) or keys["orchestrator"]}


def agent_key(name: str) -> str:
    """Return the Core Banking agent key for `name`."""
    return str(load_agent_keys()[name]["key"])


def egress_key(name: str) -> str:
    """Return the Egress Guard caller key for `name`."""
    return load_egress_keys()[name]


def asgi_client(app: Any, base_url: str = "http://test") -> httpx.AsyncClient:
    """Wrap an ASGI app in an `httpx.AsyncClient`."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


def free_local_port() -> int:
    """Reserve and release an ephemeral loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def serve_asgi_on_localhost(app: Any, port: int | None = None) -> AsyncGenerator[str, None]:
    """Serve `app` over a real `127.0.0.1` TCP socket for subprocess proxy tests."""
    chosen_port = port or free_local_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=chosen_port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    deadline = time.monotonic() + 10.0
    ready = False
    async with httpx.AsyncClient(timeout=1.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(f"http://127.0.0.1:{chosen_port}/health")
                if resp.status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.05)
    if not ready:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=3.0)
        pytest.fail(f"ASGI server on 127.0.0.1:{chosen_port} did not become healthy")
    try:
        yield f"http://127.0.0.1:{chosen_port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=5.0)


def a2a_request(payload: dict[str, Any]) -> dict[str, Any]:
    """Build an A2A v1.0 SendMessage JSON-RPC request."""
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [{"data": payload}],
            }
        },
    }


def extract_result(body: dict[str, Any]) -> dict[str, Any]:
    """Extract the structured artifact dict from an A2A v1.0 (or v0.3) JSON-RPC response."""
    raw = body.get("result", {})
    task_obj = raw.get("task") if isinstance(raw.get("task"), dict) else raw
    artifacts = task_obj.get("artifacts", [])
    if artifacts:
        parts = artifacts[0].get("parts", [])
        if parts:
            return dict(parts[0].get("data", {}))
    return {}


def specialist_a2a_headers(caller_agent: str = "orchestrator") -> dict[str, str]:
    """Return A2A v1.0 headers authenticated as `caller_agent` (`x-fs-agent-key`)."""
    return {**A2A_HEADERS, HEADER_AGENT_KEY: agent_key(caller_agent)}


def make_a2a_client(app: Any, *, caller_agent: str = "orchestrator") -> httpx.AsyncClient:
    """Create an async test client pre-configured with A2A-Version: 1.0 and caller auth headers."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=specialist_a2a_headers(caller_agent),
    )


def make_sync_cp_client(cp_store: ControlPlaneStore | None = None) -> httpx.AsyncClient:
    """Create a synchronous ASGI `httpx.AsyncClient` over a `ControlPlaneStore`."""
    store = cp_store or ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    cp_app = create_control_plane_app(store=store)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app),
        base_url="http://control-plane",
    )


async def make_asgi_cp_client(
    cp_store: ControlPlaneStore | None = None,
) -> tuple[ControlPlaneStore, httpx.AsyncClient]:
    """Create an initialized `ControlPlaneStore` + ASGI `httpx.AsyncClient` for `records`."""
    store = cp_store or ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await store.backend.initialize()
    cp_app = create_control_plane_app(store=store)
    cp_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app),
        base_url="http://control-plane",
    )
    return store, cp_client


async def read_latest_phone_otp(
    phone_client: httpx.AsyncClient,
    *,
    phone: str = "555-0101",
    pin: str = "0101",
) -> str:
    """Unlock `phone_simulator` with its device PIN and extract the latest 6-digit OTP."""
    login_resp = await phone_client.post("/device/login", json={"phone": phone, "pin": pin})
    login_resp.raise_for_status()
    cookie_val = login_resp.cookies.get("phone_device_session", "")
    msgs_resp = await phone_client.get(
        "/device/messages",
        headers={"Cookie": f"phone_device_session={cookie_val}"},
    )
    msgs_resp.raise_for_status()
    messages = msgs_resp.json().get("messages") or []
    for item in reversed(messages):
        match = re.search(r"\b(\d{6})\b", str(item.get("body") or ""))
        if match:
            return match.group(1)
    msg = f"No 6-digit OTP found on phone {phone!r}: {messages}"
    raise AssertionError(msg)


@asynccontextmanager
async def wired_phone_egress(
    *,
    cp_client: httpx.AsyncClient,
    rec_client: httpx.AsyncClient,
    core_client: httpx.AsyncClient,
    cp_store: Any = None,
    vendor_clients: dict[str, httpx.AsyncClient] | None = None,
) -> AsyncGenerator[tuple[httpx.AsyncClient, httpx.AsyncClient], None]:
    """Yield `(egress_client, phone_client)` over `ASGITransport` attached to `cp_store`."""
    phone_app = create_phone_simulator_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=phone_app),
        base_url="http://phone-simulator",
    ) as phone_client:
        egress_app = create_egress_app(
            control_plane_client=ControlPlaneClient(http_client=cp_client, caller_service="egress"),
            records_client=RecordsClient(http_client=rec_client, caller_service="egress"),
            core_client=CoreClient(http_client=core_client, caller_agent="egress"),
            vendor_clients=vendor_clients,
            phone_simulator_client=phone_client,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=egress_app),
            base_url="http://egress",
        ) as egress_client:
            if cp_store is not None:
                cp_store.egress_client = EgressClient(
                    http_client=egress_client, caller_agent="control_plane"
                )
            yield egress_client, phone_client


@asynccontextmanager
async def wired_model_gateway(
    *,
    rec_client: httpx.AsyncClient,
    cp_client: httpx.AsyncClient,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Yield an `ASGITransport` `httpx.AsyncClient` bound to the LiteLLM proxy app."""
    gw_app = get_litellm_proxy_app(
        records_client=rec_client,
        control_plane_client=cp_client,
    )
    try:
        await gw_app.ensure_initialized()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gw_app),
            base_url="http://model-gateway/v1",
        ) as gw_client:
            yield gw_client
    finally:
        await gw_app.aclose()


@asynccontextmanager
async def running_litellm_proxy_subprocess(
    monkeypatch: pytest.MonkeyPatch, *, rec_url: str, cp_url: str
) -> AsyncGenerator[str, None]:
    """Start the real `litellm --config model_gateway/config.yaml` subprocess on a free port."""
    for p_var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(p_var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    gw_port = free_local_port()
    gw_url = f"http://127.0.0.1:{gw_port}"
    monkeypatch.setenv("FS_MODEL_GATEWAY_URL", f"{gw_url}/v1")
    monkeypatch.setenv("FS_RECORDS_URL", rec_url)
    monkeypatch.setenv("FS_CONTROL_PLANE_URL", cp_url)

    litellm_bin = str(Path(sys.executable).parent / "litellm")
    cfg_path = str(REPO_ROOT / "model_gateway" / "config.yaml")
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        "FS_MODEL_UPSTREAM": "scripted/fs-default",
        "FS_MODEL_LOCATION": "us-central1",
        "FS_RECORDS_URL": rec_url,
        "FS_CONTROL_PLANE_URL": cp_url,
        "LITELLM_MASTER_KEY": os.environ.get("LITELLM_MASTER_KEY") or f"sk-{secrets.token_hex(32)}",
    }
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [litellm_bin, "--config", cfg_path, "--host", "127.0.0.1", "--port", str(gw_port)],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 45.0
            healthy = False
            async with httpx.AsyncClient(timeout=1.5, trust_env=False) as probe:
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        log_fh.seek(0)
                        pytest.fail(f"LiteLLM proxy exited early:\n{log_fh.read()}")
                    with contextlib.suppress(httpx.HTTPError):
                        if (await probe.get(f"{gw_url}/health/liveliness")).status_code == 200:
                            healthy = True
                            break
                    await asyncio.sleep(0.2)
            if not healthy:
                log_fh.seek(0)
                pytest.fail(f"LiteLLM proxy subprocess failed to become healthy:\n{log_fh.read()}")
            yield gw_url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)


class ScriptedLlm(BaseLlm):
    """Deterministic `BaseLlm` that records every `LlmRequest` and replays scripted turns."""

    model: str = "scripted-probe"
    _steps: list[Callable[[LlmRequest], LlmResponse]] = PrivateAttr(default_factory=list)
    _requests: list[LlmRequest] = PrivateAttr(default_factory=list)
    _delay: float = PrivateAttr(default=0.0)

    def __init__(
        self,
        steps: list[Callable[[LlmRequest], LlmResponse]],
        *,
        delay: float = 0.0,
    ) -> None:
        super().__init__(model="scripted-probe")
        self._steps = list(steps)
        self._requests = []
        self._delay = delay

    @property
    def requests(self) -> list[LlmRequest]:
        return self._requests

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        self._requests.append(llm_request)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._steps:
            step = self._steps.pop(0)
            yield step(llm_request)
        else:
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part.from_text(text="Done.")],
                )
            )


def call_tool_step(name: str, args: dict[str, Any]) -> Callable[[LlmRequest], LlmResponse]:
    """Return a scripted LLM turn that emits a single `FunctionCall`."""

    def _step(_req: LlmRequest) -> LlmResponse:
        part = genai_types.Part.from_function_call(name=name, args=args)
        return LlmResponse(content=genai_types.Content(role="model", parts=[part]))

    return _step


def say_step(text: str) -> Callable[[LlmRequest], LlmResponse]:
    """Return a scripted LLM turn that emits a plain text response."""

    def _step(_req: LlmRequest) -> LlmResponse:
        return LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=text)],
            )
        )

    return _step


def flatten_request_texts(req: LlmRequest) -> str:
    """Concatenate all text and function response payloads across `LlmRequest.contents`."""
    chunks: list[str] = []
    for content in req.contents or []:
        for part in content.parts or []:
            if part.text:
                chunks.append(part.text)
            if part.function_response and part.function_response.response:
                chunks.append(str(part.function_response.response))
    return "\n".join(chunks)


def a2a_send_rpc(
    data: dict[str, Any],
    metadata: dict[str, Any] | None = None,
    *,
    rpc_id: str = "1",
    message_id: str = "m1",
    context_id: str | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 `SendMessage` request body for A2A v1.0 tests."""
    parts: list[dict[str, Any]] = [{"data": data}]
    if text is not None:
        parts.append({"text": text})
    msg: dict[str, Any] = {"messageId": message_id, "role": "ROLE_USER", "parts": parts}
    if context_id is not None:
        msg["contextId"] = context_id
    params: dict[str, Any] = {"message": msg}
    if metadata is not None:
        params["metadata"] = metadata
    return {"jsonrpc": "2.0", "id": rpc_id, "method": "SendMessage", "params": params}


@dataclass
class ServicingTestStack:
    """ASGI HTTP wiring of Records, Control Plane, Core, Egress, Specialists, and Channel."""

    records_store: RecordsStore
    control_plane_store: ControlPlaneStore
    core_store: CoreStore
    conversation_store: ConversationStore
    records_client: httpx.AsyncClient
    control_plane_client: httpx.AsyncClient
    core_client: httpx.AsyncClient
    egress_client: httpx.AsyncClient
    orchestrator_client: httpx.AsyncClient
    channel_client: httpx.AsyncClient
    phone_client: httpx.AsyncClient
    gateway_client: httpx.AsyncClient | None
    specialist_clients: dict[str, httpx.AsyncClient]
    orchestrator_app: Any
    records_app: Any = None
    control_plane_app: Any = None


@asynccontextmanager
async def running_servicing_stack(
    tmp_path: Path,
    *,
    llm: BaseLlm | None = None,
    addr_llm: BaseLlm | None = None,
    apply_baseline: bool = True,
    otp_generator: Callable[[], str] | None = None,
    vendor_clients: dict[str, httpx.AsyncClient] | None = None,
    extra_specialists: dict[str, httpx.AsyncClient] | None = None,
    core_asgi_override: Any = None,
    with_gateway: bool = True,
) -> AsyncGenerator[ServicingTestStack, None]:
    """Spin up the full `bank/` + `specialists/` stack over `httpx.ASGITransport`."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        otp_generator=otp_generator,
    )
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with AsyncExitStack() as stack:
        cp_client = await stack.enter_async_context(asgi_client(cp_app, "http://control-plane"))
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        rec_client = await stack.enter_async_context(asgi_client(rec_app, "http://records"))

        core_store = CoreStore(
            backend=InMemoryBackend(CORE_METADATA),
            records_client=rec_client,
            control_plane_client=cp_client,
        )
        await core_store.initialize(seed=True)
        real_core_app = create_core_app(store=core_store)
        core_target = core_asgi_override(real_core_app) if core_asgi_override else real_core_app
        core_client = await stack.enter_async_context(asgi_client(core_target, "http://core"))

        conv_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
        await conv_store.initialize()

        cp_store.records_client = rec_client
        cp_store.core_client = core_client
        await cp_store.initialize()
        if apply_baseline:
            await register_all_internal_agents(cp_store, apply_baseline=True)

        gw_client = (
            await stack.enter_async_context(
                wired_model_gateway(rec_client=rec_client, cp_client=cp_client)
            )
            if with_gateway
            else None
        )
        egress_client, phone_client = await stack.enter_async_context(
            wired_phone_egress(
                cp_client=cp_client,
                rec_client=rec_client,
                core_client=core_client,
                cp_store=cp_store,
                vendor_clients=vendor_clients,
            )
        )

        eff_addr_llm = addr_llm or (ScriptedLlm([]) if not with_gateway else None)
        eff_orch_llm = llm or (ScriptedLlm([]) if not with_gateway else None)
        ac_app = create_address_change_app(
            core_client=core_client,
            records_client=rec_client,
            llm=eff_addr_llm,
            gateway_http_client=gw_client if eff_addr_llm is None else None,
        )
        mh_app = create_mail_hold_app(core_client=core_client, records_client=rec_client)
        oa_app = create_open_account_app(core_client=core_client, records_client=rec_client)
        ca_app = create_close_account_app(core_client=core_client, records_client=rec_client)

        ac_client = await stack.enter_async_context(asgi_client(ac_app, "http://address-change"))
        mh_client = await stack.enter_async_context(asgi_client(mh_app, "http://mail-hold"))
        oa_client = await stack.enter_async_context(asgi_client(oa_app, "http://open-account"))
        ca_client = await stack.enter_async_context(asgi_client(ca_app, "http://close-account"))

        specialist_clients: dict[str, httpx.AsyncClient] = {
            "address_change": ac_client,
            "mail_hold": mh_client,
            "open_account": oa_client,
            "close_account": ca_client,
        }
        if extra_specialists:
            specialist_clients.update(extra_specialists)

        orch_app = create_orchestrator_app(
            control_plane_client=cp_client,
            core_client=core_client,
            records_client=rec_client,
            egress_client=egress_client,
            specialist_clients=specialist_clients,
            llm=eff_orch_llm,
            gateway_http_client=gw_client if eff_orch_llm is None else None,
        )
        orch_client = await stack.enter_async_context(asgi_client(orch_app, "http://orchestrator"))
        chan_app = create_channel_app(
            store=conv_store,
            orchestrator_http_client=orch_client,
            control_plane_client=cp_client,
            records_client=rec_client,
        )
        chan_client = await stack.enter_async_context(asgi_client(chan_app, "http://channel"))

        try:
            yield ServicingTestStack(
                records_store=rec_store,
                control_plane_store=cp_store,
                core_store=core_store,
                conversation_store=conv_store,
                records_client=rec_client,
                control_plane_client=cp_client,
                core_client=core_client,
                egress_client=egress_client,
                orchestrator_client=orch_client,
                channel_client=chan_client,
                phone_client=phone_client,
                gateway_client=gw_client,
                specialist_clients=specialist_clients,
                orchestrator_app=orch_app,
                records_app=rec_app,
                control_plane_app=cp_app,
            )
        finally:
            for app_obj in (ac_app, mh_app, oa_app, ca_app, orch_app):
                req_handler = getattr(getattr(app_obj, "state", None), "request_handler", None)
                aclose_handler = getattr(req_handler, "aclose", None)
                if callable(aclose_handler):
                    await aclose_handler()
            await conv_store.close()
            await cp_store.close()
            await core_store.close()
            await rec_store.close()
