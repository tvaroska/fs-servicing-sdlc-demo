"""LiteLLM Model Gateway proxy, per-agent keys, masking, route lockdowns, and YAML script tests."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI, Request
from google.adk.models.lite_llm import LiteLlm

from bank.channel.server import create_channel_app
from bank.common.adk.llm import build_litellm_model
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_LITELLM_METADATA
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
from bank.egress.server import create_egress_app
from bank.orchestrator.agent import build_orchestrator_agent
from bank.orchestrator.server import create_orchestrator_app
from bank.orchestrator.toolset import ServicingToolset
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from model_gateway.litellm_provider import ScriptedCustomLLM
from model_gateway.records_logger import log_model_call_to_records, records_logger_callback
from scripts.register_agents import apply_baseline_to_store
from specialists.address_change.agent import build_address_change_agent
from specialists.address_change.server import AGENT_CARD as ADDR_CARD
from specialists.address_change.server import create_address_change_app
from tests.conftest import (
    ScriptedLlm,
    a2a_send_rpc,
    asgi_client,
    customer_headers,
    make_sync_cp_client,
    running_litellm_proxy_subprocess,
    running_servicing_stack,
    serve_asgi_on_localhost,
    specialist_a2a_headers,
    staff_headers,
)
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)


def test_orchestrator_and_address_change_use_litellm_and_no_runtime_fakes() -> None:
    """Both LLM agents build `LiteLlm(model='openai/fs-default')`; runtime fakes are absent."""
    model_keys = load_model_keys()
    orch_agent = build_orchestrator_agent(
        toolset=ServicingToolset(), gateway_url="http://localhost:4000/v1"
    )
    addr_agent = build_address_change_agent(gateway_url="http://localhost:4000/v1")

    assert isinstance(orch_agent.model, LiteLlm) and isinstance(addr_agent.model, LiteLlm)
    assert orch_agent.model.model == "openai/fs-default"
    assert addr_agent.model.model == "openai/fs-default"
    assert (
        getattr(orch_agent.model, "_additional_args", {}).get("api_key")
        == model_keys["orchestrator"]
    )
    assert (
        getattr(addr_agent.model, "_additional_args", {}).get("api_key")
        == model_keys["address_change"]
    )
    assert not (REPO_ROOT / "model_gateway" / "server.py").exists()
    assert not (REPO_ROOT / "model_gateway" / "scripted.py").exists()

    forbidden_tokens = (
        "FS_MODEL_PROVIDER",
        "ScriptedGatewayLlm",
        "AddressChangeDefaultLlm",
        "model_gateway.server",
    )
    for rel_dir in ("bank", "specialists", "model_gateway", "docker", "scripts"):
        for path in sorted((REPO_ROOT / rel_dir).rglob("*")):
            if not path.is_file() or path.suffix not in {".py", ".sh", ".env", ".yaml", ".yml"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for forbidden in forbidden_tokens:
                assert forbidden not in text, f"{forbidden} still in {path}"


@pytest.mark.asyncio
async def test_address_change_calls_gateway_over_http_and_versions_come_from_model_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`address_change` calls gateway over HTTP and `records` stamps versions from `model_calls`."""
    async with running_servicing_stack(tmp_path) as stack:
        monkeypatch.setenv("FS_MODEL_UPSTREAM", "bogus/env-default-never-used")
        ac_client = stack.specialist_clients["address_change"]
        addr_vals = {
            "street": "742 Evrgreen Ter",
            "city": "Springfeld",
            "state": "IL",
            "zip_code": "62704",
        }
        payload = ServicingPayload(mode="prepare", skill="address_change", values=addr_vals)
        rpc_body = a2a_send_rpc(
            payload.model_dump(mode="json"),
            {
                "fs.identity": issue_identity_token("CUST001", "customer"),
                "fs.request_id": "req_addr_e2",
                "fs.conversation_id": "conv_addr_e2",
            },
            message_id="m_addr_1",
            context_id="conv_addr_e2",
        )
        r1 = await ac_client.post("/", headers=specialist_a2a_headers(), json=rpc_body)
        assert r1.status_code == 200
        part_data = r1.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
        assert part_data["status"] == "input_required"

        mc_rows = await stack.records_store.backend.select_rows(
            "model_calls", where={"request_id": "req_addr_e2"}
        )
        assert len(mc_rows) >= 1
        assert all(
            r["agent"] == "address_change" and r["model_upstream"] == "scripted/fs-default"
            for r in mc_rows
        )
        tl = (
            await stack.records_client.get(
                "/requests/req_addr_e2", headers=staff_headers("auditor", "auditor")
            )
        ).json()
        assert tl["model_calls"][0]["model_upstream"] == "scripted/fs-default"


@pytest.mark.asyncio
async def test_real_litellm_proxy_subprocess_uc1_and_key_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real `litellm --config model_gateway/config.yaml` subprocess runs UC1 with masked prompt
    and refuses/logs invalid or revoked agent keys.
    """
    vendor_app, _, _ = create_recorded_card_vendor_app(version="1.0.0")
    async with (
        asgi_client(vendor_app, "http://card-vendor") as vendor_client,
        running_servicing_stack(
            tmp_path,
            apply_baseline=False,
            vendor_clients={"card_services": vendor_client},
            with_gateway=False,
            llm=ScriptedLlm([]),
        ) as stack,
    ):
        cp_store = stack.control_plane_store
        await upload_vendor_card(
            cp_store,
            card=build_python_signed_vendor_card("1"),
            staff_id="dana",
            request_id="req_sub_v1",
        )
        await review_catalog_agent(
            cp_store,
            name="card_services",
            reviewer_id="dana",
            decision="approve",
            data_scopes={"freeze_card": ["card_token"]},
        )
        await second_approve_catalog_agent(
            cp_store, name="card_services", approver_id="coo", decision="approve"
        )
        await register_internal_agent(cp_store, card=ADDR_CARD, image_digest="sha256:addr_sub")
        revoked_fetches = 0

        async def counting_cp_asgi(scope: Any, receive: Any, send: Any) -> None:
            nonlocal revoked_fetches
            if scope.get("type") == "http" and scope.get("path") == "/catalog/revoked-keys":
                revoked_fetches += 1
            await stack.control_plane_app(scope, receive, send)

        async with (
            serve_asgi_on_localhost(stack.records_app) as rec_url,
            serve_asgi_on_localhost(counting_cp_asgi) as cp_url,
            running_litellm_proxy_subprocess(monkeypatch, rec_url=rec_url, cp_url=cp_url) as gw_url,
        ):
            egress_app = create_egress_app(
                control_plane_client=stack.control_plane_client,
                records_client=stack.records_client,
                core_client=stack.core_client,
                vendor_clients={"card_services": vendor_client},
            )
            async with asgi_client(egress_app, "http://egress") as egress_client:
                orch_app = create_orchestrator_app(
                    control_plane_client=stack.control_plane_client,
                    core_client=stack.core_client,
                    records_client=stack.records_client,
                    egress_client=egress_client,
                )
                async with asgi_client(orch_app, "http://orchestrator") as orch_client:
                    chan_app = create_channel_app(
                        store=stack.conversation_store,
                        orchestrator_http_client=orch_client,
                        control_plane_client=stack.control_plane_client,
                        records_client=stack.records_client,
                    )
                    async with asgi_client(chan_app, "http://channel") as chan_client:
                        john_hdr = customer_headers("CUST001")
                        aud_hdr = staff_headers("auditor", "auditor")
                        conv_id = (
                            await chan_client.post("/conversations", headers=john_hdr)
                        ).json()["conversation_id"]
                        msg_body = {
                            "message": "Please freeze my credit card ending 4821 for CUST001"
                        }
                        chat_res = (
                            await chan_client.post(
                                f"/conversations/{conv_id}/messages",
                                headers=john_hdr,
                                json=msg_body,
                            )
                        ).json()
                        assert chat_res["status"] == "completed"
                        tl = (
                            await stack.records_client.get(
                                f"/requests/{chat_res['request_id']}", headers=aud_hdr
                            )
                        ).json()
                        assert len(tl["model_calls"]) == 1
                        mc = tl["model_calls"][0]
                        assert (
                            mc["agent"] == "orchestrator"
                            and mc["model_upstream"] == "scripted/fs-default"
                        )
                        prompt_blob = json.dumps(mc["prompt_messages"])
                        assert "CUST001" not in prompt_blob and "[MASKED_CUSTOMER]" in prompt_blob

                        hi_payload = {
                            "model": "fs-default",
                            "messages": [{"role": "user", "content": "Hi"}],
                        }
                        auth_hdr = {"Authorization": f"Bearer {load_model_keys()['orchestrator']}"}
                        async with httpx.AsyncClient(
                            base_url=gw_url, timeout=5.0, trust_env=False
                        ) as gw_http:
                            for p in (
                                "/",
                                "/docs",
                                "/redoc",
                                "/openapi.json",
                                "/ui",
                                "/.well-known/litellm-ui-config",
                            ):
                                assert (await gw_http.get(p)).status_code == 404
                            assert (
                                await gw_http.get("/v1/models", headers=auth_hdr)
                            ).status_code in {403, 404}
                            cmpl_body = {"model": "fs-default", "prompt": "Hello"}
                            assert (
                                await gw_http.post(
                                    "/v1/completions", headers=auth_hdr, json=cmpl_body
                                )
                            ).status_code in {403, 404}
                            assert (
                                await gw_http.post(
                                    "/v1/chat/completions",
                                    headers=auth_hdr,
                                    json={**hi_payload, "stream": True},
                                )
                            ).status_code == 400
                            fetches_before = revoked_fetches
                            for idx in (1, 2):
                                m_str = json.dumps(
                                    {
                                        "request_id": f"req_p24_{idx}",
                                        "conversation_id": f"conv_p24_{idx}",
                                        "agent": "orchestrator",
                                    }
                                )
                                r_ok = await gw_http.post(
                                    "/v1/chat/completions",
                                    headers={**auth_hdr, HEADER_LITELLM_METADATA: m_str},
                                    json=hi_payload,
                                )
                                assert r_ok.status_code == 200
                            assert (revoked_fetches - fetches_before) <= 1

                            bad_hdr = {
                                "Authorization": "Bearer invalid_agent_key",
                                HEADER_LITELLM_METADATA: json.dumps(
                                    {"request_id": "req_bad_key", "conversation_id": "conv_bad"}
                                ),
                            }
                            assert (
                                await gw_http.post(
                                    "/v1/chat/completions", headers=bad_hdr, json=hi_payload
                                )
                            ).status_code in (401, 403)

                            addr_key = load_model_keys()["address_change"]
                            await suspend_catalog_agent(
                                cp_store,
                                name="address_change",
                                staff_id="dana",
                                request_id="req_suspend_addr",
                            )
                            await asyncio.sleep(2.1)
                            rev_hdr = {
                                "Authorization": f"Bearer {addr_key}",
                                HEADER_LITELLM_METADATA: json.dumps(
                                    {
                                        "request_id": "req_revoked_key",
                                        "conversation_id": "conv_rev",
                                        "agent": "address_change",
                                    }
                                ),
                            }
                            assert (
                                await gw_http.post(
                                    "/v1/chat/completions", headers=rev_hdr, json=hi_payload
                                )
                            ).status_code in (401, 403)

                        bad_tl = (
                            await stack.records_client.get("/requests/req_bad_key", headers=aud_hdr)
                        ).json()
                        unauth_tl = (
                            await stack.records_client.get(
                                "/requests/req_auth_failed", headers=aud_hdr
                            )
                        ).json()
                        rev_tl = (
                            await stack.records_client.get(
                                "/requests/req_revoked_key", headers=aud_hdr
                            )
                        ).json()
                        assert bad_tl["model_calls"] == []
                        assert any(
                            m["status"] == "failure" and m["agent"] == "unknown"
                            for m in unauth_tl["model_calls"]
                        )
                        assert any(
                            m["status"] == "failure" and m["agent"] == "address_change"
                            for m in rev_tl["model_calls"]
                        )


def test_model_gateway_zero_import_side_effects_and_no_gcloud_dir() -> None:
    """`model_gateway/` writes no env vars at import, starts no subprocesses, patches no classes,
    and no repo file mentions a gcloud config directory.
    """
    clean_env = {
        k: v for k, v in os.environ.items() if k not in {"FS_MODEL_UPSTREAM", "FS_MODEL_LOCATION"}
    }
    clean_env["PYTHONPATH"] = str(REPO_ROOT)
    probe_code = (
        "import json, os\nb = dict(os.environ)\n"
        "import model_gateway.custom_auth, model_gateway.litellm_provider\n"
        "import model_gateway.masking, model_gateway.records_logger\na = dict(os.environ)\n"
        "added = {k: a[k] for k in set(a) - set(b)}\n"
        "changed = {k: (b[k], a[k]) for k in (set(a) & set(b)) if b[k] != a[k]}\n"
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
    assert diff["added"] == {} and diff["changed"] == {}

    for py_path in sorted((REPO_ROOT / "model_gateway").rglob("*.py")):
        src = py_path.read_text(encoding="utf-8")
        assert "os.environ[" not in src and "VertexBase." not in src
        tree = ast.parse(src, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(a.name != "subprocess" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "subprocess"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"setdefault", "pop", "update", "clear"} or not (
                    isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "environ"
                )

    from tests.test_repo_hygiene import _iter_repo_files

    forbidden_a, forbidden_b = ".config/" + "gcloud", "gcloud-" + "personal"
    if (REPO_ROOT / ".git").exists():
        git_out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files"], capture_output=True, text=True, check=True
        ).stdout.splitlines()
        candidate_files = [REPO_ROOT / rel for rel in git_out]
    else:
        candidate_files = list(_iter_repo_files())

    for fpath in candidate_files:
        if fpath.is_file() and fpath.suffix not in {".png", ".gif", ".ico", ".woff2", ".lock"}:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
            assert forbidden_a not in text and forbidden_b not in text

    assert "FS_MODEL_PROVIDER" not in (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "docs/demo-guide.md" in (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "gcloud auth application-default login" in (
        REPO_ROOT / "docs" / "demo-guide.md"
    ).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_per_call_litellm_metadata_isolated_across_concurrent_conversations(
    tmp_path: Path,
) -> None:
    """Concurrent conversations on shared Orchestrator `LiteLlm` isolate `ContextVar` metadata."""
    vendor_app, _, _ = create_recorded_card_vendor_app(version="1.0.0")
    async with (
        asgi_client(vendor_app, "http://card-vendor") as vendor_client,
        running_servicing_stack(
            tmp_path,
            apply_baseline=False,
            vendor_clients={"card_services": vendor_client},
            with_gateway=False,
            llm=ScriptedLlm([]),
        ) as stack,
    ):
        await apply_baseline_to_store(
            stack.control_plane_store,
            internal_cards=[],
            vendor_card=build_python_signed_vendor_card("1"),
        )
        both_arrived = asyncio.Event()
        in_flight = 0
        gw_probe = FastAPI()

        @gw_probe.get("/health")
        async def gw_health() -> dict[str, str]:
            return {"status": "ok"}

        @gw_probe.post("/v1/chat/completions")
        async def chat_completions(request: Request) -> dict[str, Any]:
            nonlocal in_flight
            body = await request.json()
            messages = list(body.get("messages") or [])
            meta = json.loads(request.headers.get(HEADER_LITELLM_METADATA, "{}") or "{}")
            req_id = str(meta.get("request_id") or "missing_req")
            conv_id = str(meta.get("conversation_id") or "missing_conv")
            usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}

            async def _log(resp_text: str | None, tcs: list[str]) -> None:
                await log_model_call_to_records(
                    request_id=req_id,
                    conversation_id=conv_id,
                    agent="orchestrator",
                    model_alias="fs-default",
                    model_upstream="scripted/fs-default",
                    prompt_messages=messages,
                    response_text=resp_text,
                    tool_calls=tcs,
                    status="success",
                    records_client=stack.records_client,
                )

            if not any(m.get("role") == "tool" for m in messages):
                in_flight += 1
                if in_flight >= 2:
                    both_arrived.set()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(both_arrived.wait(), timeout=2.0)
                await _log(None, ["request_human_handoff"])
                fn_call = {
                    "name": "request_human_handoff",
                    "arguments": json.dumps({"reason": f"Rate {conv_id}"}),
                }
                tc = {"id": f"tc_{conv_id}", "type": "function", "function": fn_call}
                choice = {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {"role": "assistant", "content": None, "tool_calls": [tc]},
                }
                return {
                    "id": f"cmpl-1-{conv_id}",
                    "object": "chat.completion",
                    "created": 1762617600,
                    "model": "scripted/fs-default",
                    "choices": [choice],
                    "usage": usage,
                }

            await _log(f"Handled {conv_id}", [])
            msg = {"role": "assistant", "content": f"Handled {conv_id}"}
            return {
                "id": f"cmpl-2-{conv_id}",
                "object": "chat.completion",
                "created": 1762617601,
                "model": "scripted/fs-default",
                "choices": [{"index": 0, "finish_reason": "stop", "message": msg}],
                "usage": usage,
            }

        async with serve_asgi_on_localhost(gw_probe) as probe_url:
            shared_llm = build_litellm_model("orchestrator", gateway_url=f"{probe_url}/v1")
            orch_app = create_orchestrator_app(
                control_plane_client=stack.control_plane_client,
                core_client=stack.core_client,
                records_client=stack.records_client,
                egress_client=stack.egress_client,
                llm=shared_llm,
            )
            async with asgi_client(orch_app, "http://orchestrator") as orch_client:
                chan_app = create_channel_app(
                    store=stack.conversation_store,
                    orchestrator_http_client=orch_client,
                    control_plane_client=stack.control_plane_client,
                    records_client=stack.records_client,
                )
                async with asgi_client(chan_app, "http://channel") as chan_c:
                    john_hdr = {HEADER_IDENTITY: issue_identity_token("CUST001", "customer")}
                    maria_hdr = {HEADER_IDENTITY: issue_identity_token("CUST002", "customer")}
                    conv_a = (await chan_c.post("/conversations", headers=john_hdr)).json()[
                        "conversation_id"
                    ]
                    conv_b = (await chan_c.post("/conversations", headers=maria_hdr)).json()[
                        "conversation_id"
                    ]
                    res_a, res_b = await asyncio.gather(
                        chan_c.post(
                            f"/conversations/{conv_a}/messages",
                            headers=john_hdr,
                            json={"message": "Is this the best rate for John?"},
                        ),
                        chan_c.post(
                            f"/conversations/{conv_b}/messages",
                            headers=maria_hdr,
                            json={"message": "Is this the best rate for Maria?"},
                        ),
                    )
                    assert res_a.status_code == 200 and res_b.status_code == 200
                    rows_a = await stack.records_store.backend.select_rows(
                        "model_calls", where={"request_id": res_a.json()["request_id"]}
                    )
                    rows_b = await stack.records_store.backend.select_rows(
                        "model_calls", where={"request_id": res_b.json()["request_id"]}
                    )
                    assert len(rows_a) == 2 and all(r["conversation_id"] == conv_a for r in rows_a)
                    assert len(rows_b) == 2 and all(r["conversation_id"] == conv_b for r in rows_b)


@pytest.mark.asyncio
async def test_missing_gateway_url_fails_at_startup_and_bank_never_imports_model_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing `FS_MODEL_GATEWAY_URL` fails at startup; `bank/` never imports `model_gateway`."""
    monkeypatch.delenv("FS_MODEL_GATEWAY_URL", raising=False)
    monkeypatch.delenv("FS_RECORDS_URL", raising=False)
    monkeypatch.delenv("FS_CONTROL_PLANE_URL", raising=False)

    for factory in (
        lambda: build_litellm_model("orchestrator"),
        create_orchestrator_app,
        create_address_change_app,
    ):
        with pytest.raises(RuntimeError, match="FS_MODEL_GATEWAY_URL"):
            factory()

    prev_rec_client = records_logger_callback.records_client
    records_logger_callback.records_client = None
    try:
        rec_store = RecordsStore(
            backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
        )
        await rec_store.initialize()
        rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
        assert records_logger_callback.records_client is None
        async with asgi_client(rec_app, "http://records") as rec_http:
            cp_store = ControlPlaneStore(
                backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_http
            )
            await cp_store.initialize()
            _ = create_control_plane_app(store=cp_store)
            assert records_logger_callback.records_client is None
            await cp_store.close()
        await rec_store.close()
    finally:
        records_logger_callback.records_client = prev_rec_client

    for sub in ("bank", "specialists"):
        for py_path in sorted((REPO_ROOT / sub).rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    assert all(not a.name.startswith("model_gateway") for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith("model_gateway")


@pytest.mark.asyncio
async def test_scripted_provider_one_yaml_per_agent_loaded_once_no_hardcoded_address_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`config/scripted_model/` loads 2 YAML files once at init with no hardcoded address flow."""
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
    assert load_count == 2

    r_orch = await provider.acompletion(
        "scripted/fs-default",
        [{"role": "user", "content": "Please freeze my credit card ending 4821"}],
        metadata={"agent": "orchestrator"},
    )
    orch_tc = (r_orch.choices[0].message.tool_calls or [])[0]
    assert orch_tc.function.name == "freeze_card"  # type: ignore[union-attr]

    r_addr = await provider.acompletion(
        "scripted/fs-default",
        [{"role": "user", "content": "mode=prepare skill=address_change"}],
        metadata={"agent": "address_change"},
    )
    addr_tc = (r_addr.choices[0].message.tool_calls or [])[0]
    assert addr_tc.function.name == "check_address"  # type: ignore[union-attr]
    assert load_count == 2

    provider_src = (REPO_ROOT / "model_gateway" / "litellm_provider.py").read_text(encoding="utf-8")
    for forbidden in (
        "address change specialist",
        "ADDRESS_FOLLOWUP_QUESTION",
        "propose_change",
        "submit_change",
        "check_address",
        "os.environ",
    ):
        assert forbidden not in provider_src
