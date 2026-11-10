"""Shared test fixtures and helpers for A2A v1.0 agent tests."""

import atexit
import os
import re
import shutil
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient, RecordsClient
from bank.common.keys import write_all_keys
from bank.common.store import InMemoryBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.egress.server import create_egress_app
from model_gateway.litellm_provider import get_litellm_proxy_app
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


def a2a_request(payload: dict) -> dict:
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


def extract_result(body: dict) -> dict:
    """Extract the structured artifact dict from an A2A v1.0 (or v0.3) JSON-RPC response."""
    raw = body.get("result", {})
    task_obj = raw.get("task") if isinstance(raw.get("task"), dict) else raw
    artifacts = task_obj.get("artifacts", [])
    if artifacts:
        parts = artifacts[0].get("parts", [])
        if parts:
            return parts[0].get("data", {})
    return {}


def make_a2a_client(app) -> httpx.AsyncClient:
    """Create an async test client pre-configured with A2A-Version: 1.0 headers."""
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers=A2A_HEADERS,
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
):
    """Yield `(egress_client, phone_client)` over `ASGITransport` attached to `cp_store`."""
    phone_app = create_phone_simulator_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=phone_app),
        base_url="http://phone-simulator",
    ) as phone_client:
        egress_app = create_egress_app(
            control_plane_client=ControlPlaneClient(
                http_client=cp_client, caller_service="egress"
            ),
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
):
    """Yield an `ASGITransport` `httpx.AsyncClient` bound to the LiteLLM proxy app."""
    gw_app = get_litellm_proxy_app(
        records_client=rec_client,
        control_plane_client=cp_client,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gw_app),
            base_url="http://model-gateway/v1",
        ) as gw_client:
            yield gw_client
    finally:
        await gw_app.aclose()
