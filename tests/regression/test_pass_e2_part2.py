"""Failing-first HTTP regression tests for Pass E2 Part 2 (One Model Path, Review B3)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from google.adk.models.lite_llm import LiteLlm

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.keys import REPO_ROOT, load_model_keys
from bank.common.servicing import ServicingPayload
from bank.common.store import InMemoryBackend
from bank.control_plane.catalog import (
    register_internal_agent,
    review_catalog_agent,
    second_approve_catalog_agent,
    suspend_catalog_agent,
    upload_vendor_card,
)
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.agent import build_orchestrator_agent
from bank.orchestrator.server import create_orchestrator_app
from bank.orchestrator.toolset import ServicingToolset
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from specialists.address_change.agent import build_address_change_agent
from specialists.address_change.server import (
    AGENT_CARD as ADDR_CARD,
)
from specialists.address_change.server import (
    create_address_change_app,
)
from tests.conftest import make_sync_cp_client, wired_model_gateway
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.asynccontextmanager
async def _serve_asgi_on_localhost(app: Any):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.setblocking(False)
    port = int(sock.getsockname()[1])
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    deadline = time.monotonic() + 10.0
    ready = False
    async with httpx.AsyncClient(timeout=1.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(f"http://127.0.0.1:{port}/health")
                if resp.status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.05)
    try:
        if not ready:
            pytest.fail(f"ASGI test server on 127.0.0.1:{port} failed to become ready")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=5.0)
        sock.close()


def test_e2_p2_1_orchestrator_and_address_change_use_litellm_and_no_runtime_fakes() -> None:
    """Part 2.1-2.3: Both agents build `LiteLlm(model='openai/fs-default')` with per-agent keys;
    `FS_MODEL_PROVIDER`, `ScriptedGatewayLlm`, `AddressChangeDefaultLlm`, `model_gateway/server.py`,
    and `model_gateway/scripted.py` are deleted from runtime modules.
    """
    model_keys = load_model_keys()
    toolset = ServicingToolset()
    orch_agent = build_orchestrator_agent(
        toolset=toolset, gateway_url="http://localhost:4000/v1"
    )
    addr_agent = build_address_change_agent(gateway_url="http://localhost:4000/v1")

    assert isinstance(orch_agent.model, LiteLlm)
    assert isinstance(addr_agent.model, LiteLlm)
    assert orch_agent.model.model == "openai/fs-default"
    assert addr_agent.model.model == "openai/fs-default"
    orch_key = getattr(orch_agent.model, "_additional_args", {}).get("api_key")
    addr_key = getattr(addr_agent.model, "_additional_args", {}).get("api_key")
    assert orch_key == model_keys["orchestrator"]
    assert addr_key == model_keys["address_change"]

    assert not (REPO_ROOT / "model_gateway" / "server.py").exists()
    assert not (REPO_ROOT / "model_gateway" / "scripted.py").exists()

    for rel_dir in ("bank", "specialists", "model_gateway", "docker", "scripts"):
        for path in sorted((REPO_ROOT / rel_dir).rglob("*")):
            if not path.is_file() or path.suffix not in {".py", ".sh", ".env", ".yaml", ".yml"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert "FS_MODEL_PROVIDER" not in text, f"FS_MODEL_PROVIDER still in {path}"
            assert "ScriptedGatewayLlm" not in text, f"ScriptedGatewayLlm still in {path}"
            assert "AddressChangeDefaultLlm" not in text, f"AddressChangeDefaultLlm still in {path}"
            assert "model_gateway.server" not in text, f"model_gateway.server still in {path}"


@pytest.mark.asyncio
async def test_e2_p2_2_address_change_calls_gateway_over_http_and_versions_come_from_model_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part 2.1, 2.2, 2.4: `address_change` calls the model gateway over HTTP with its own agent
    key, and `records` stamps `versions.model_upstream` from the gateway's `model_calls` log
    rather than an `os.environ` default.
    """
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA),
            records_client=rec_client,
        )
        await cp_store.initialize()
        await register_internal_agent(cp_store, card=ADDR_CARD, image_digest="sha256:addr_e2")
        await review_catalog_agent(
            cp_store,
            name="address_change",
            reviewer_id="dana",
            decision="approve",
            data_scopes={
                "address_change": ["street", "city", "state", "zip_code", "mailing_address"]
            },
        )
        await second_approve_catalog_agent(
            cp_store,
            name="address_change",
            approver_id="coo",
            decision="approve",
        )
        cp_app = create_control_plane_app(store=cp_store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
        ) as cp_client:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=core_app), base_url="http://core"
                ) as core_client,
                wired_model_gateway(rec_client=rec_client, cp_client=cp_client) as gw_client,
            ):
                ac_app = create_address_change_app(
                    core_client=core_client,
                    records_client=rec_client,
                    gateway_http_client=gw_client,
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=ac_app), base_url="http://address-change"
                ) as ac_client:
                    john_tok = issue_identity_token("CUST001", "customer")
                    # Set a bogus env var to prove versions come from model_calls, not env default
                    monkeypatch.setenv("FS_MODEL_UPSTREAM", "bogus/env-default-never-used")

                    rpc_body = {
                        "jsonrpc": "2.0",
                        "id": "1",
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "messageId": "m_addr_1",
                                "role": "ROLE_USER",
                                "contextId": "conv_addr_e2",
                                "parts": [
                                    {
                                        "data": ServicingPayload(
                                            mode="prepare",
                                            skill="address_change",
                                            values={
                                                "street": "742 Evrgreen Ter",
                                                "city": "Springfeld",
                                                "state": "IL",
                                                "zip_code": "62704",
                                            },
                                        ).model_dump(mode="json")
                                    }
                                ],
                            },
                            "metadata": {
                                "fs.identity_token": john_tok,
                                "fs.request_id": "req_addr_e2",
                                "fs.conversation_id": "conv_addr_e2",
                            },
                        },
                    }
                    r1 = await ac_client.post(
                        "/", headers={"A2A-Version": "1.0"}, json=rpc_body
                    )
                    assert r1.status_code == 200
                    art1 = r1.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
                    assert art1["status"] == "input_required"

                    mc_rows = await rec_store.backend.select_rows(
                        "model_calls", where={"request_id": "req_addr_e2"}
                    )
                    assert len(mc_rows) >= 1
                    assert all(r["agent"] == "address_change" for r in mc_rows)
                    assert all(r["model_upstream"] == "scripted/fs-default" for r in mc_rows)

                    # Verify versions.model_upstream is from model_calls
                    auditor_tok = issue_identity_token("auditor", "auditor")
                    tl = (
                        await rec_client.get(
                            "/requests/req_addr_e2",
                            headers={HEADER_IDENTITY: auditor_tok},
                        )
                    ).json()
                    assert len(tl["model_calls"]) >= 1
                    assert tl["model_calls"][0]["model_upstream"] == "scripted/fs-default"

            await core_store.close()
        await cp_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_e2_p2_3_real_litellm_proxy_subprocess_uc1_and_key_revocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part 2.5: Start the real `litellm --config model_gateway/config.yaml` proxy as a subprocess
    with scripted upstream, real `custom_auth`, and `records` callback; send UC1 chat through
    the orchestrator over HTTP; assert 1 `model_calls` row with real upstream and masked prompt,
    and assert an invalid or revoked agent key is refused and recorded.
    """
    for proxy_var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(proxy_var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    gw_port = _free_local_port()

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with _serve_asgi_on_localhost(rec_app) as rec_url:
        async with httpx.AsyncClient(
            base_url=rec_url, timeout=10.0, trust_env=False
        ) as rec_client:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                cp_store = ControlPlaneStore(
                    backend=InMemoryBackend(CONTROL_PLANE_METADATA),
                    records_client=rec_client,
                    core_client=core_client,
                )
                await cp_store.initialize()
                v1_card = build_python_signed_vendor_card("1")
                await upload_vendor_card(
                    cp_store, card=v1_card, staff_id="dana", request_id="req_sub_v1"
                )
                await review_catalog_agent(
                    cp_store,
                    name="card_services",
                    reviewer_id="dana",
                    decision="approve",
                    data_scopes={"freeze_card": ["card_token"]},
                    request_id="req_sub_rev",
                )
                await second_approve_catalog_agent(
                    cp_store,
                    name="card_services",
                    approver_id="coo",
                    decision="approve",
                    request_id="req_sub_app",
                )
                await register_internal_agent(
                    cp_store, card=ADDR_CARD, image_digest="sha256:addr_sub"
                )
                cp_app = create_control_plane_app(store=cp_store)

                async with _serve_asgi_on_localhost(cp_app) as cp_url:
                    async with httpx.AsyncClient(
                        base_url=cp_url, timeout=10.0, trust_env=False
                    ) as cp_client:
                        core_store.control_plane_client = cp_client
                        gw_url = f"http://127.0.0.1:{gw_port}"
                        monkeypatch.setenv("FS_MODEL_GATEWAY_URL", f"{gw_url}/v1")
                        monkeypatch.setenv("FS_RECORDS_URL", rec_url)
                        monkeypatch.setenv("FS_CONTROL_PLANE_URL", cp_url)

                        litellm_bin = str(Path(sys.executable).parent / "litellm")
                        env = dict(os.environ)
                        env["PYTHONPATH"] = str(REPO_ROOT)
                        env["FS_MODEL_UPSTREAM"] = "scripted/fs-default"
                        env["FS_MODEL_LOCATION"] = "us-central1"
                        env["FS_RECORDS_URL"] = rec_url
                        env["FS_CONTROL_PLANE_URL"] = cp_url

                        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as log_fh:
                            proc = subprocess.Popen(
                                [
                                    litellm_bin,
                                    "--config",
                                    str(REPO_ROOT / "model_gateway" / "config.yaml"),
                                    "--host",
                                    "127.0.0.1",
                                    "--port",
                                    str(gw_port),
                                ],
                                cwd=str(REPO_ROOT),
                                env=env,
                                stdout=log_fh,
                                stderr=subprocess.STDOUT,
                                text=True,
                            )
                            try:
                                deadline = time.monotonic() + 25.0
                                healthy = False
                                async with httpx.AsyncClient(
                                    timeout=1.5, trust_env=False
                                ) as probe:
                                    while time.monotonic() < deadline:
                                        if proc.poll() is not None:
                                            log_fh.seek(0)
                                            out = log_fh.read()
                                            pytest.fail(f"LiteLLM proxy exited early:\n{out}")
                                        try:
                                            hr = await probe.get(f"{gw_url}/health/liveliness")
                                            if hr.status_code == 200:
                                                healthy = True
                                                break
                                        except httpx.HTTPError:
                                            pass
                                        await asyncio.sleep(0.25)
                                assert healthy, "LiteLLM proxy subprocess failed to become healthy"

                                vendor_app, _, _ = create_recorded_card_vendor_app(version="1.0.0")
                                async with httpx.AsyncClient(
                                    transport=httpx.ASGITransport(app=vendor_app),
                                    base_url="http://card-vendor",
                                ) as vendor_client:
                                    egress_app = create_egress_app(
                                        control_plane_client=cp_client,
                                        records_client=rec_client,
                                        core_client=core_client,
                                        vendor_clients={"card_services": vendor_client},
                                    )
                                    async with httpx.AsyncClient(
                                        transport=httpx.ASGITransport(app=egress_app),
                                        base_url="http://egress",
                                    ) as egress_client:
                                        orch_app = create_orchestrator_app(
                                            control_plane_client=cp_client,
                                            core_client=core_client,
                                            records_client=rec_client,
                                            egress_client=egress_client,
                                        )
                                        async with httpx.AsyncClient(
                                            transport=httpx.ASGITransport(app=orch_app),
                                            base_url="http://orchestrator",
                                        ) as orch_client:
                                            chan_store = ConversationStore(
                                                backend=InMemoryBackend(CHANNEL_METADATA)
                                            )
                                            await chan_store.initialize()
                                            chan_app = create_channel_app(
                                                store=chan_store,
                                                orchestrator_http_client=orch_client,
                                                control_plane_client=cp_client,
                                                records_client=rec_client,
                                            )
                                            async with httpx.AsyncClient(
                                                transport=httpx.ASGITransport(app=chan_app),
                                                base_url="http://channel",
                                            ) as chan_client:
                                                john_tok = issue_identity_token(
                                                    "CUST001", "customer"
                                                )
                                                auditor_tok = issue_identity_token(
                                                    "auditor", "auditor"
                                                )
                                                conv_id = (
                                                    await chan_client.post(
                                                        "/conversations",
                                                        headers={HEADER_IDENTITY: john_tok},
                                                    )
                                                ).json()["conversation_id"]

                                                chat_res = (
                                                    await chan_client.post(
                                                        f"/conversations/{conv_id}/messages",
                                                        headers={HEADER_IDENTITY: john_tok},
                                                        json={
                                                            "message": (
                                                                "Please freeze my credit card "
                                                                "ending 4821 for CUST001"
                                                            )
                                                        },
                                                    )
                                                ).json()
                                                assert chat_res["status"] == "completed"
                                                req_id = chat_res["request_id"]

                                                tl = (
                                                    await rec_client.get(
                                                        f"/requests/{req_id}",
                                                        headers={HEADER_IDENTITY: auditor_tok},
                                                    )
                                                ).json()
                                                assert len(tl["model_calls"]) == 1
                                                mc = tl["model_calls"][0]
                                                assert mc["agent"] == "orchestrator"
                                                assert (
                                                    mc["model_upstream"] == "scripted/fs-default"
                                                )
                                                prompt_blob = json.dumps(mc["prompt_messages"])
                                                assert "CUST001" not in prompt_blob
                                                assert "[MASKED_CUSTOMER]" in prompt_blob

                                                # Invalid agent key is refused and recorded
                                                async with httpx.AsyncClient(
                                                    base_url=gw_url, timeout=5.0, trust_env=False
                                                ) as gw_http:
                                                    bad_resp = await gw_http.post(
                                                        "/v1/chat/completions",
                                                        headers={
                                                            "Authorization": (
                                                                "Bearer invalid_agent_key"
                                                            ),
                                                            "x-litellm-spend-logs-metadata": (
                                                                json.dumps(
                                                                    {
                                                                        "request_id": "req_bad_key",
                                                                        "conversation_id": (
                                                                            "conv_bad"
                                                                        ),
                                                                    }
                                                                )
                                                            ),
                                                        },
                                                        json={
                                                            "model": "fs-default",
                                                            "messages": [
                                                                {
                                                                    "role": "user",
                                                                    "content": "Hello",
                                                                }
                                                            ],
                                                        },
                                                    )
                                                    assert bad_resp.status_code in (401, 403)

                                                    # Revoke key and verify refused + recorded
                                                    addr_key = load_model_keys()["address_change"]
                                                    await suspend_catalog_agent(
                                                        cp_store,
                                                        name="address_change",
                                                        staff_id="dana",
                                                        request_id="req_suspend_addr",
                                                    )
                                                    await asyncio.sleep(2.1)
                                                    rev_resp = await gw_http.post(
                                                        "/v1/chat/completions",
                                                        headers={
                                                            "Authorization": f"Bearer {addr_key}",
                                                            "x-litellm-spend-logs-metadata": (
                                                                json.dumps(
                                                                    {
                                                                        "request_id": (
                                                                            "req_revoked_key"
                                                                        ),
                                                                        "conversation_id": (
                                                                            "conv_rev"
                                                                        ),
                                                                        "agent": "address_change",
                                                                    }
                                                                )
                                                            ),
                                                        },
                                                        json={
                                                            "model": "fs-default",
                                                            "messages": [
                                                                {
                                                                    "role": "user",
                                                                    "content": "Hello",
                                                                }
                                                            ],
                                                        },
                                                    )
                                                    assert rev_resp.status_code in (401, 403)

                                                bad_tl = (
                                                    await rec_client.get(
                                                        "/requests/req_bad_key",
                                                        headers={HEADER_IDENTITY: auditor_tok},
                                                    )
                                                ).json()
                                                rev_tl = (
                                                    await rec_client.get(
                                                        "/requests/req_revoked_key",
                                                        headers={HEADER_IDENTITY: auditor_tok},
                                                    )
                                                ).json()
                                                assert any(
                                                    m["status"] == "failure"
                                                    for m in bad_tl["model_calls"]
                                                )
                                                assert any(
                                                    m["status"] == "failure"
                                                    and m["agent"] == "address_change"
                                                    for m in rev_tl["model_calls"]
                                                )
                                            await chan_store.close()
                            finally:
                                proc.terminate()
                                try:
                                    proc.wait(timeout=5.0)
                                except subprocess.TimeoutExpired:
                                    proc.kill()
                                    proc.wait(timeout=5.0)
                await cp_store.close()
            await core_store.close()
    await rec_store.close()
