"""Failing-first HTTP regression tests for Pass E3 Part 2 (Clean Model Door)."""

from __future__ import annotations

import ast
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
import yaml
from fastapi import FastAPI, Request

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_LITELLM_METADATA
from bank.common.keys import REPO_ROOT, load_model_keys
from bank.common.llm import build_litellm_model
from bank.common.store import InMemoryBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from model_gateway.litellm_provider import ScriptedCustomLLM
from model_gateway.records_logger import log_model_call_to_records, records_logger_callback
from scripts.register_agents import apply_baseline_to_store
from specialists.address_change.server import create_address_change_app
from tests.conftest import make_sync_cp_client
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _serve_asgi_on_localhost(app: Any, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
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
    if not ready:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=3.0)
        pytest.fail(f"ASGI server on 127.0.0.1:{port} did not become healthy")
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=5.0)


def test_e3_p2_1_model_gateway_zero_import_side_effects_and_no_gcloud_dir() -> None:
    """Part 2.1: `model_gateway/` starts no subprocesses, writes no env vars at import,
    patches no library classes, no repo file mentions a gcloud config directory, `.env.example`
    omits `FS_MODEL_PROVIDER`, and docs specify `gcloud auth application-default login`.
    """
    # 1. Importing all model_gateway modules in a clean process writes no env vars
    clean_env = {
        k: v for k, v in os.environ.items() if k not in {"FS_MODEL_UPSTREAM", "FS_MODEL_LOCATION"}
    }
    clean_env["PYTHONPATH"] = str(REPO_ROOT)
    probe_code = (
        "import json, os\n"
        "before = dict(os.environ)\n"
        "import model_gateway.custom_auth\n"
        "import model_gateway.litellm_provider\n"
        "import model_gateway.masking\n"
        "import model_gateway.records_logger\n"
        "after = dict(os.environ)\n"
        "added = {k: after[k] for k in set(after) - set(before)}\n"
        "changed = {\n"
        "    k: (before[k], after[k])\n"
        "    for k in set(after) & set(before)\n"
        "    if before[k] != after[k]\n"
        "}\n"
        "print(json.dumps({'added': added, 'changed': changed}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(REPO_ROOT),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    diff = json.loads(proc.stdout.strip().splitlines()[-1])
    assert diff["added"] == {}, f"model_gateway wrote env vars at import: {diff['added']}"
    assert diff["changed"] == {}, f"model_gateway mutated env vars at import: {diff['changed']}"

    # 2. AST check on model_gateway/: no subprocess, no os.environ writes, no library class patches
    for py_path in sorted((REPO_ROOT / "model_gateway").rglob("*.py")):
        src = py_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "subprocess", f"subprocess imported in {py_path}"
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "subprocess", f"subprocess imported in {py_path}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (
                    isinstance(node.func.value, ast.Attribute)
                    and isinstance(node.func.value.value, ast.Name)
                    and node.func.value.value.id == "os"
                    and node.func.value.attr == "environ"
                    and node.func.attr in {"setdefault", "pop", "update", "clear"}
                ):
                    pytest.fail(f"os.environ.{node.func.attr} called in {py_path}")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Subscript) and isinstance(
                        target.value, ast.Attribute
                    ):
                        if (
                            isinstance(target.value.value, ast.Name)
                            and target.value.value.id == "os"
                            and target.value.attr == "environ"
                        ):
                            pytest.fail(f"os.environ[...] written in {py_path}")
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                        assert target.value.id != "VertexBase", (
                            f"Library class VertexBase monkeypatched in {py_path}"
                        )

    # 3. No tracked file in the repo mentions a gcloud config directory
    from tests.test_repo_hygiene import _iter_repo_files

    forbidden_dir_a = ".config/" + "gcloud"
    forbidden_dir_b = "gcloud-" + "personal"
    if (REPO_ROOT / ".git").exists():
        candidate_files = [
            REPO_ROOT / rel
            for rel in subprocess.run(
                ["git", "-C", str(REPO_ROOT), "ls-files"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
        ]
    else:
        candidate_files = list(_iter_repo_files())
    for fpath in candidate_files:
        rel = str(fpath.relative_to(REPO_ROOT))
        if not fpath.is_file() or fpath.suffix in {".png", ".gif", ".ico", ".woff2", ".lock"}:
            continue
        text = fpath.read_text(encoding="utf-8", errors="ignore")
        assert forbidden_dir_a not in text, f"{rel} mentions prohibited cloud cli directory"
        assert forbidden_dir_b not in text, f"{rel} mentions prohibited cloud cli directory"

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "FS_MODEL_PROVIDER" not in env_example

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "gcloud auth application-default login" in readme


@pytest.mark.asyncio
async def test_e3_p2_2_per_call_litellm_metadata_isolated_across_concurrent_conversations(
    tmp_path: Path,
) -> None:
    """Part 2.2: Two conversations run in parallel on the shared Orchestrator `LiteLlm` instance;
    every `model_calls` row carries its own `request_id` and `conversation_id`.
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
            await apply_baseline_to_store(cp_store, internal_cards=[], vendor_card=v1_card)
            cp_app = create_control_plane_app(store=cp_store)

            both_arrived = asyncio.Event()
            in_flight_first_calls = 0

            gw_probe = FastAPI()

            @gw_probe.get("/health")
            async def gw_health() -> dict[str, str]:
                return {"status": "ok"}

            @gw_probe.post("/v1/chat/completions")
            async def chat_completions(request: Request) -> dict[str, Any]:
                nonlocal in_flight_first_calls
                body = await request.json()
                messages = list(body.get("messages") or [])
                raw_hdr = request.headers.get(HEADER_LITELLM_METADATA, "{}")
                meta = json.loads(raw_hdr) if raw_hdr else {}
                req_id = str(meta.get("request_id") or "missing_req")
                conv_id = str(meta.get("conversation_id") or "missing_conv")

                has_tool_reply = any(m.get("role") == "tool" for m in messages)
                if not has_tool_reply:
                    in_flight_first_calls += 1
                    if in_flight_first_calls >= 2:
                        both_arrived.set()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(both_arrived.wait(), timeout=2.0)

                    await log_model_call_to_records(
                        request_id=req_id,
                        conversation_id=conv_id,
                        agent="orchestrator",
                        model_alias="fs-default",
                        model_upstream="scripted/fs-default",
                        prompt_messages=messages,
                        response_text=None,
                        tool_calls=["request_human_handoff"],
                        status="success",
                        records_client=rec_client,
                    )
                    return {
                        "id": f"cmpl-1-{conv_id}",
                        "object": "chat.completion",
                        "created": 1762617600,
                        "model": "scripted/fs-default",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": f"tc_{conv_id}",
                                            "type": "function",
                                            "function": {
                                                "name": "request_human_handoff",
                                                "arguments": json.dumps(
                                                    {"reason": f"Rate question from {conv_id}"}
                                                ),
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }

                await log_model_call_to_records(
                    request_id=req_id,
                    conversation_id=conv_id,
                    agent="orchestrator",
                    model_alias="fs-default",
                    model_upstream="scripted/fs-default",
                    prompt_messages=messages,
                    response_text=f"Handled {conv_id}",
                    tool_calls=[],
                    status="success",
                    records_client=rec_client,
                )
                return {
                    "id": f"cmpl-2-{conv_id}",
                    "object": "chat.completion",
                    "created": 1762617601,
                    "model": "scripted/fs-default",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": f"Handled {conv_id}",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 5, "total_tokens": 20},
                }

            vendor_app, _, _ = create_recorded_card_vendor_app(version="1.0.0")
            probe_port = _free_local_port()
            async with (
                _serve_asgi_on_localhost(gw_probe, probe_port) as probe_url,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
                ) as cp_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=vendor_app), base_url="http://card-vendor"
                ) as vendor_client,
            ):
                core_store.control_plane_client = cp_client
                egress_app = create_egress_app(
                    control_plane_client=cp_client,
                    records_client=rec_client,
                    core_client=core_client,
                    vendor_clients={"card_services": vendor_client},
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
                ) as egress_client:
                    shared_llm = build_litellm_model("orchestrator", gateway_url=f"{probe_url}/v1")
                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        egress_client=egress_client,
                        llm=shared_llm,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=orch_app), base_url="http://orchestrator"
                    ) as orch_client:
                        chan_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
                        await chan_store.initialize()
                        chan_app = create_channel_app(
                            store=chan_store,
                            orchestrator_http_client=orch_client,
                            control_plane_client=cp_client,
                            records_client=rec_client,
                        )
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=chan_app), base_url="http://channel"
                        ) as chan_client:
                            john_tok = issue_identity_token("CUST001", "customer")
                            maria_tok = issue_identity_token("CUST002", "customer")

                            conv_a = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]
                            conv_b = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: maria_tok}
                                )
                            ).json()["conversation_id"]

                            res_a, res_b = await asyncio.gather(
                                chan_client.post(
                                    f"/conversations/{conv_a}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={"message": "Is this the best rate for John?"},
                                ),
                                chan_client.post(
                                    f"/conversations/{conv_b}/messages",
                                    headers={HEADER_IDENTITY: maria_tok},
                                    json={"message": "Is this the best rate for Maria?"},
                                ),
                            )
                            assert res_a.status_code == 200
                            assert res_b.status_code == 200
                            req_a = res_a.json()["request_id"]
                            req_b = res_b.json()["request_id"]

                            rows_a = await rec_store.backend.select_rows(
                                "model_calls", where={"request_id": req_a}
                            )
                            rows_b = await rec_store.backend.select_rows(
                                "model_calls", where={"request_id": req_b}
                            )
                            assert len(rows_a) == 2, f"Expected 2 model_calls for A, got {rows_a}"
                            assert len(rows_b) == 2, f"Expected 2 model_calls for B, got {rows_b}"
                            assert all(r["conversation_id"] == conv_a for r in rows_a)
                            assert all(r["conversation_id"] == conv_b for r in rows_b)

                        await chan_store.close()
            await cp_store.close()
        await core_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_e3_p2_3_missing_gateway_url_fails_at_startup_and_bank_never_imports_model_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part 2.3: Missing `FS_MODEL_GATEWAY_URL` fails at startup (no in-process proxy fallback);
    `create_control_plane_app` and `create_records_app` do not touch `model_gateway` globals;
    nothing under `bank/` or `specialists/` imports `model_gateway`.
    """
    monkeypatch.delenv("FS_MODEL_GATEWAY_URL", raising=False)
    monkeypatch.delenv("FS_RECORDS_URL", raising=False)
    monkeypatch.delenv("FS_CONTROL_PLANE_URL", raising=False)

    with pytest.raises(RuntimeError, match="FS_MODEL_GATEWAY_URL"):
        build_litellm_model("orchestrator")

    with pytest.raises(RuntimeError, match="FS_MODEL_GATEWAY_URL"):
        create_orchestrator_app()

    with pytest.raises(RuntimeError, match="FS_MODEL_GATEWAY_URL"):
        create_address_change_app()

    # Records and Control Plane factories do not touch model_gateway globals
    prev_rec_client = records_logger_callback.records_client
    records_logger_callback.records_client = None
    try:
        rec_store = RecordsStore(
            backend=InMemoryBackend(RECORDS_METADATA),
            anchor_path=tmp_path / "anchors.log",
        )
        await rec_store.initialize()
        _ = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
        assert records_logger_callback.records_client is None

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
            ),
            base_url="http://records",
        ) as rec_http:
            cp_store = ControlPlaneStore(
                backend=InMemoryBackend(CONTROL_PLANE_METADATA),
                records_client=rec_http,
            )
            await cp_store.initialize()
            _ = create_control_plane_app(store=cp_store)
            assert records_logger_callback.records_client is None
            await cp_store.close()
        await rec_store.close()
    finally:
        records_logger_callback.records_client = prev_rec_client

    # AST check: nothing under bank/ or specialists/ imports model_gateway
    for sub in ("bank", "specialists"):
        for py_path in sorted((REPO_ROOT / sub).rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("model_gateway"), (
                            f"{py_path} imports {alias.name}"
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith("model_gateway"), (
                        f"{py_path} imports from {node.module}"
                    )


@pytest.mark.asyncio
async def test_e3_p2_4_proxy_routes_reject_stream_disable_docs_ui_and_share_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part 2.4: Real LiteLLM proxy accepts only `/v1/chat/completions` (+ health) for agent keys,
    rejects `stream=true`, disables docs/OpenAPI/UI, and builds `RevokedKeyCache` once at startup.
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

    rec_port = _free_local_port()
    cp_port = _free_local_port()
    gw_port = _free_local_port()

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with _serve_asgi_on_localhost(rec_app, rec_port) as rec_url:
        async with httpx.AsyncClient(base_url=rec_url, timeout=10.0, trust_env=False) as rec_http:
            cp_store = ControlPlaneStore(
                backend=InMemoryBackend(CONTROL_PLANE_METADATA),
                records_client=rec_http,
            )
            await cp_store.initialize()
            cp_base_app = create_control_plane_app(store=cp_store)

            revoked_fetches = 0

            async def counting_cp_asgi(scope: Any, receive: Any, send: Any) -> None:
                nonlocal revoked_fetches
                if scope.get("type") == "http" and scope.get("path") == "/catalog/revoked-keys":
                    revoked_fetches += 1
                await cp_base_app(scope, receive, send)

            async with _serve_asgi_on_localhost(counting_cp_asgi, cp_port) as cp_url:
                gw_url = f"http://127.0.0.1:{gw_port}"
                litellm_bin = str(Path(sys.executable).parent / "litellm")
                env = dict(os.environ)
                env["PYTHONPATH"] = str(REPO_ROOT)
                env["FS_MODEL_UPSTREAM"] = "scripted/fs-default"
                env["FS_MODEL_LOCATION"] = "us-central1"
                env["FS_RECORDS_URL"] = rec_url
                env["FS_CONTROL_PLANE_URL"] = cp_url

                with tempfile.TemporaryFile(mode="w+") as log_fh:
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
                        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as probe:
                            while time.monotonic() < deadline:
                                if proc.poll() is not None:
                                    log_fh.seek(0)
                                    pytest.fail(f"LiteLLM exited early:\n{log_fh.read()}")
                                try:
                                    hr = await probe.get(f"{gw_url}/health/liveliness")
                                    if hr.status_code == 200:
                                        healthy = True
                                        break
                                except httpx.HTTPError:
                                    pass
                                await asyncio.sleep(0.2)
                        assert healthy, "LiteLLM proxy failed to become healthy"

                        orch_key = load_model_keys()["orchestrator"]
                        auth_hdr = {"Authorization": f"Bearer {orch_key}"}
                        async with httpx.AsyncClient(
                            base_url=gw_url, timeout=5.0, trust_env=False
                        ) as gw_http:
                            # Docs, OpenAPI, Redoc, and Admin UI are disabled
                            for disabled_path in (
                                "/",
                                "/docs",
                                "/redoc",
                                "/openapi.json",
                                "/ui",
                                "/.well-known/litellm-ui-config",
                            ):
                                r_doc = await gw_http.get(disabled_path)
                                assert r_doc.status_code == 404, (
                                    f"Expected 404 on {disabled_path}, got {r_doc.status_code}"
                                )

                            # Non-chat-completions routes rejected even with valid agent key
                            r_models = await gw_http.get("/v1/models", headers=auth_hdr)
                            assert r_models.status_code in (403, 404)
                            r_comp = await gw_http.post(
                                "/v1/completions",
                                headers=auth_hdr,
                                json={"model": "fs-default", "prompt": "Hello"},
                            )
                            assert r_comp.status_code in (403, 404)

                            # stream=true and two valid /v1/chat/completions calls share
                            # one startup RevokedKeyCache (1 fetch across all 3 authenticated calls)
                            fetches_before = revoked_fetches
                            r_stream = await gw_http.post(
                                "/v1/chat/completions",
                                headers=auth_hdr,
                                json={
                                    "model": "fs-default",
                                    "messages": [{"role": "user", "content": "Hello"}],
                                    "stream": True,
                                },
                            )
                            assert r_stream.status_code == 400

                            for idx in (1, 2):
                                r_ok = await gw_http.post(
                                    "/v1/chat/completions",
                                    headers={
                                        **auth_hdr,
                                        HEADER_LITELLM_METADATA: json.dumps(
                                            {
                                                "request_id": f"req_p24_{idx}",
                                                "conversation_id": f"conv_p24_{idx}",
                                                "agent": "orchestrator",
                                            }
                                        ),
                                    },
                                    json={
                                        "model": "fs-default",
                                        "messages": [{"role": "user", "content": "Hello"}],
                                    },
                                )
                                assert r_ok.status_code == 200
                            assert (revoked_fetches - fetches_before) == 1, (
                                f"Expected 1 cached revoked-keys fetch across 3 calls, "
                                f"got {revoked_fetches - fetches_before}"
                            )
                    finally:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5.0)
            await cp_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_e3_p2_5_scripted_provider_one_yaml_per_agent_loaded_once_no_hardcoded_address_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part 2.5: `config/scripted_model/` has one YAML script per agent (`orchestrator.yaml`,
    `address_change.yaml`), loaded once at `ScriptedCustomLLM` init, with no hardcoded
    `address_change` prompt-matching flow and no env/global mutations per request.
    """
    yaml_files = sorted(p.name for p in (REPO_ROOT / "config" / "scripted_model").glob("*.yaml"))
    assert yaml_files == ["address_change.yaml", "orchestrator.yaml"]

    real_safe_load = yaml.safe_load
    load_count = 0

    def counting_safe_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal load_count
        load_count += 1
        return real_safe_load(*args, **kwargs)

    monkeypatch.setattr(yaml, "safe_load", counting_safe_load)
    provider = ScriptedCustomLLM()
    loads_at_init = load_count
    assert loads_at_init == 2

    # Subsequent calls do not reload YAML files
    r_orch = await provider.acompletion(
        "scripted/fs-default",
        [{"role": "user", "content": "Please freeze my credit card ending 4821"}],
        metadata={"agent": "orchestrator"},
    )
    orch_tc = (r_orch.choices[0].message.tool_calls or [])[0]
    assert getattr(orch_tc, "function", None) is not None
    assert orch_tc.function.name == "freeze_card"  # type: ignore[union-attr]

    r_addr = await provider.acompletion(
        "scripted/fs-default",
        [{"role": "user", "content": "mode=prepare skill=address_change"}],
        metadata={"agent": "address_change"},
    )
    addr_tc = (r_addr.choices[0].message.tool_calls or [])[0]
    assert getattr(addr_tc, "function", None) is not None
    assert addr_tc.function.name == "check_address"  # type: ignore[union-attr]
    assert load_count == loads_at_init

    provider_src = (REPO_ROOT / "model_gateway" / "litellm_provider.py").read_text(encoding="utf-8")
    for forbidden in (
        "address change specialist",
        "ADDRESS_FOLLOWUP_QUESTION",
        "propose_change",
        "submit_change",
        "check_address",
        "os.environ",
    ):
        assert forbidden not in provider_src, (
            f"Hardcoded flow or env mutation {forbidden!r} still in litellm_provider.py"
        )
