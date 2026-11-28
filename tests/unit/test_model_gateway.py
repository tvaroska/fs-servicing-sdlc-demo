"""Unit tests for `model_gateway`: static keys, revocation, PII masking, and records logging."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from a2a.types import AgentSkill

from bank.common.adk.llm import build_litellm_model, close_litellm_model, litellm_call_context
from bank.common.keys import load_model_keys
from bank.common.servicing import SkillExtensionSpec, build_servicing_agent_card
from bank.common.store import InMemoryBackend
from bank.control_plane.catalog import register_internal_agent, suspend_catalog_agent
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from model_gateway.custom_auth import ModelAuthError, verify_model_caller_key
from model_gateway.litellm_provider import get_litellm_proxy_app
from model_gateway.masking import mask_messages, mask_text


def test_masking_redacts_pan_account_and_customer_ids_but_keeps_handles() -> None:
    raw = (
        "Customer CUST001 wants to move $5,200.00 from ACC-1001 (checking ending 1001) "
        "to account 123456789012 and cancel card 4532 0151 1283 0366 (debit ending 4421)."
    )
    masked = mask_text(raw)
    assert "CUST001" not in masked
    assert "ACC-1001" not in masked
    assert "123456789012" not in masked
    assert "4532 0151 1283 0366" not in masked
    assert "[MASKED_CUSTOMER]" in masked
    assert "[MASKED_ACCOUNT]" in masked
    assert "[MASKED_CARD]" in masked
    # Customer-facing 4-digit handles are preserved
    assert "checking ending 1001" in masked
    assert "debit ending 4421" in masked

    lower_masked = mask_text("lowercase cust001 and acc-1001 plus mixed Cust002 / Acc-2001")
    assert "cust001" not in lower_masked.lower()
    assert "acc-1001" not in lower_masked.lower()
    assert "cust002" not in lower_masked.lower()
    assert "acc-2001" not in lower_masked.lower()
    assert lower_masked.count("[MASKED_CUSTOMER]") == 2
    assert lower_masked.count("[MASKED_ACCOUNT]") == 2

    # S-7: IDs adjacent to underscores must still be masked while 4-digit handles stay intact
    underscore_raw = (
        "prefix_CUST001_suffix id_ACC-1001_x acct_123456789012_z "
        "card_4532015112830366_x handle_1001_ok"
    )
    underscore_masked = mask_text(underscore_raw)
    assert "CUST001" not in underscore_masked
    assert "ACC-1001" not in underscore_masked
    assert "123456789012" not in underscore_masked
    assert "4532015112830366" not in underscore_masked
    assert "handle_1001_ok" in underscore_masked


@pytest.mark.asyncio
async def test_model_gateway_auth_revocation_and_records_logging(tmp_path: Path) -> None:
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            cp_store.records_client = rec_client
            await cp_store.initialize()
            model_keys = load_model_keys()
            orch_key = model_keys["orchestrator"]
            addr_key = model_keys["address_change"]

            # Valid key resolves to agent name
            agent = await verify_model_caller_key(orch_key, control_plane_client=cp_client)
            assert agent == "orchestrator"

            # Unknown key is rejected
            with pytest.raises(ModelAuthError, match="Unrecognized"):
                await verify_model_caller_key("bad_key_123", control_plane_client=cp_client)

            # Suspend address_change -> its model key is immediately revoked
            card = build_servicing_agent_card(
                name="address_change",
                description="Address",
                url="http://localhost:8201",
                version="2.0.0",
                display_name="Address",
                owner="IT",
                risk_tier="low",
                skills=[
                    AgentSkill(
                        id="address_change", name="Address", description="Address", tags=["a"]
                    )
                ],
                skill_specs={"address_change": SkillExtensionSpec(input_schema={}, data_scope=[])},
            )
            await register_internal_agent(cp_store, card=card, image_digest="sha256:1")
            await suspend_catalog_agent(cp_store, name="address_change", staff_id="dana")

            with pytest.raises(ModelAuthError, match="revoked"):
                await verify_model_caller_key(addr_key, control_plane_client=cp_client)

            # Proxy endpoint masks prompts and logs to records
            gw_app = get_litellm_proxy_app(
                records_client=rec_client, control_plane_client=cp_client
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw_app), base_url="http://model-gateway"
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {orch_key}",
                        "x-litellm-spend-logs-metadata": (
                            '{"request_id": "req_mg_1", "conversation_id": "conv_mg_1"}'
                        ),
                    },
                    json={
                        "model": "fs-default",
                        "messages": [
                            {
                                "role": "user",
                                "content": (
                                    "I'm moving to 742 Evrgreen Ter for CUST001 and ACC-1001"
                                ),
                            }
                        ],
                    },
                )
                assert resp.status_code == 200
                choice = resp.json()["choices"][0]["message"]
                assert len(choice["tool_calls"]) == 3

                from google.adk.models.llm_request import LlmRequest
                from google.genai import types as genai_types

                msgs = mask_messages([{"role": "user", "content": "Close ACC-1001 for CUST001"}])
                assert "[MASKED_ACCOUNT]" in msgs[0]["content"]

                llm_default = build_litellm_model(
                    "orchestrator",
                    gateway_http_client=client,
                )
                assert llm_default.model == "openai/fs-default"
                req_obj = LlmRequest(
                    contents=[
                        genai_types.Content(
                            role="user",
                            parts=[genai_types.Part.from_text(text="Hello CUST001")],
                        )
                    ]
                )
                with litellm_call_context(
                    agent_name="orchestrator",
                    request_id="req_scripted_1",
                    conversation_id="conv_scripted_1",
                ):
                    async for _ in llm_default.generate_content_async(req_obj):
                        pass
                await close_litellm_model(llm_default)
                tl_s1 = await rec_store.get_request_timeline(
                    "req_scripted_1", viewer_role="auditor"
                )
                assert len(tl_s1["model_calls"]) == 1
                assert tl_s1["model_calls"][0]["agent"] == "orchestrator"

                llm_explicit = build_litellm_model(
                    "address_change",
                    api_key=orch_key,
                    gateway_http_client=client,
                )
                with litellm_call_context(
                    agent_name="address_change",
                    request_id="req_scripted_2",
                    conversation_id="conv_scripted_2",
                ):
                    async for _ in llm_explicit.generate_content_async(req_obj):
                        pass
                await close_litellm_model(llm_explicit)
                tl_s2 = await rec_store.get_request_timeline(
                    "req_scripted_2", viewer_role="auditor"
                )
                assert len(tl_s2["model_calls"]) == 1
                assert tl_s2["model_calls"][0]["agent"] == "orchestrator"

                llm_revoked = build_litellm_model(
                    "address_change",
                    gateway_http_client=client,
                )
                with pytest.raises(Exception, match="revoked"):
                    async for _ in llm_revoked.generate_content_async(req_obj):
                        pass
                await close_litellm_model(llm_revoked)

                llm_bad_key = build_litellm_model(
                    "orchestrator",
                    api_key="invalid_static_key",
                    gateway_http_client=client,
                )
                with pytest.raises(Exception, match="Unrecognized"):
                    async for _ in llm_bad_key.generate_content_async(req_obj):
                        pass
                await close_litellm_model(llm_bad_key)
            await gw_app.aclose()

        await cp_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_litellm_custom_provider_and_records_logger_callback(tmp_path: Path) -> None:
    """Verify `ScriptedCustomLLM` via `litellm.acompletion` and `RecordsLoggerCallback` hooks."""
    import litellm

    from model_gateway.litellm_provider import register_scripted_provider
    from model_gateway.records_logger import RecordsLoggerCallback
    from tests.conftest import make_asgi_cp_client

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    _, cp_client_tmp = await make_asgi_cp_client()
    rec_app = create_records_app(store=rec_store, control_plane_client=cp_client_tmp)

    register_scripted_provider()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cb = RecordsLoggerCallback(records_client=rec_client)

        raw_data = {
            "model": "fs-default",
            "messages": [
                {
                    "role": "user",
                    "content": "Freeze card 4532 0151 1283 0366 for CUST001 and ACC-1001",
                }
            ],
        }
        masked_data = await cb.async_pre_call_hook(
            {"user_id": "orchestrator"},
            cache=None,
            data=raw_data,
            call_type="acompletion",
        )
        assert "[MASKED_CARD]" in masked_data["messages"][0]["content"]
        assert "CUST001" not in masked_data["messages"][0]["content"]
        assert masked_data["metadata"]["agent"] == "orchestrator"

        resp = await litellm.acompletion(
            model="scripted/fs-default",
            messages=[{"role": "user", "content": "Please freeze my credit card ending 4821"}],
        )
        msg = resp.choices[0].message
        assert msg.tool_calls is not None
        assert len(msg.tool_calls) == 1
        assert msg.tool_calls[0].function.name == "freeze_card"

        await cb.async_log_success_event(
            kwargs={
                "model": "fs-default",
                "messages": masked_data["messages"],
                "litellm_params": {
                    "custom_llm_provider": "scripted",
                    "proxy_server_request": {
                        "headers": {
                            "x-litellm-spend-logs-metadata": (
                                '{"request_id":"req_cb_1","conversation_id":"conv_cb_1",'
                                '"agent":"orchestrator"}'
                            )
                        }
                    },
                },
            },
            response_obj=resp,
            start_time=0.0,
            end_time=0.1,
        )
        await cb.async_log_failure_event(
            kwargs={
                "model": "fs-default",
                "messages": masked_data["messages"],
                "metadata": {
                    "request_id": "req_cb_fail",
                    "conversation_id": "conv_cb_fail",
                    "agent": "orchestrator",
                },
            },
            response_obj=None,
            start_time=0.0,
            end_time=0.1,
        )

        tl_ok = await rec_store.get_request_timeline("req_cb_1", viewer_role="auditor")
        assert len(tl_ok["model_calls"]) == 1
        assert tl_ok["model_calls"][0]["tool_calls"] == ["freeze_card"]
        assert tl_ok["model_calls"][0]["status"] == "success"

        tl_fail = await rec_store.get_request_timeline("req_cb_fail", viewer_role="auditor")
        assert len(tl_fail["model_calls"]) == 1
        assert tl_fail["model_calls"][0]["status"] == "failure"

    await rec_store.close()


@pytest.mark.asyncio
async def test_records_logger_clamps_max_tokens_default() -> None:
    """`RecordsLoggerCallback` bounds missing or oversized `max_tokens` for partner upstreams."""
    from model_gateway.records_logger import DEFAULT_MAX_TOKENS, RecordsLoggerCallback

    cb = RecordsLoggerCallback()
    missing = await cb.async_pre_call_hook(
        {"user_id": "orchestrator"},
        cache=None,
        data={"model": "fs-default", "messages": [{"role": "user", "content": "hi"}]},
        call_type="acompletion",
    )
    assert missing["max_tokens"] == DEFAULT_MAX_TOKENS

    oversized = await cb.async_pre_call_hook(
        {"user_id": "orchestrator"},
        cache=None,
        data={
            "model": "fs-default",
            "max_tokens": 128000,
            "messages": [{"role": "user", "content": "hi"}],
        },
        call_type="acompletion",
    )
    assert oversized["max_tokens"] == DEFAULT_MAX_TOKENS

    small = await cb.async_pre_call_hook(
        {"user_id": "orchestrator"},
        cache=None,
        data={
            "model": "fs-default",
            "max_tokens": 512,
            "messages": [{"role": "user", "content": "hi"}],
        },
        call_type="acompletion",
    )
    assert small["max_tokens"] == 512


@pytest.mark.asyncio
async def test_keyless_failure_row_ignores_caller_headers_and_source_image_digest(
    tmp_path: Path,
) -> None:
    """S-6: Keyless gateway failure logs `unknown`/`req_auth_failed`; image digest hashes source."""
    from types import SimpleNamespace

    from bank.common.canonical import sha256_canonical
    from model_gateway.custom_auth import _PROXY_REVOKED_CACHE, user_api_key_auth
    from model_gateway.records_logger import records_logger_callback
    from scripts.register_agents import _resolve_agent_image_digest

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            prev_client = records_logger_callback.records_client
            records_logger_callback.records_client = rec_client
            tok = _PROXY_REVOKED_CACHE.set(None)
            try:
                fake_req = SimpleNamespace(
                    url=SimpleNamespace(path="/v1/chat/completions"),
                    headers={
                        "x-litellm-spend-logs-metadata": (
                            '{"agent":"orchestrator","request_id":"req_forged",'
                            '"conversation_id":"conv_forged"}'
                        )
                    },
                )
                with pytest.raises(Exception, match="Missing model gateway API key"):
                    await user_api_key_auth(fake_req, "")
            finally:
                _PROXY_REVOKED_CACHE.reset(tok)
                records_logger_callback.records_client = prev_client

            rows = await rec_store.backend.select_rows("model_calls")
            assert len(rows) == 1
            assert rows[0]["agent"] == "unknown"
            assert rows[0]["request_id"] == "req_auth_failed"
            assert rows[0]["conversation_id"] == "conv_auth_failed"
            assert rows[0]["status"] == "failure"
    await cp_store.close()
    await rec_store.close()

    # S-6: Default specialist image digest hashes specialist source tree, not just the card SHA.
    card_sha = "abc123"
    card_only_hash = (
        f"sha256:{sha256_canonical({'agent_image': 'address_change', 'card_sha': card_sha})}"
    )
    resolved = _resolve_agent_image_digest("", "address_change", card_sha)
    assert resolved.startswith("sha256:")
    assert resolved != card_only_hash
    assert resolved == _resolve_agent_image_digest("", "address_change", "different_card_sha")
