"""Approval JWS tokens, Core Banking idempotency/transactions, sanctions, and fail-closed tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse

from bank.channel.server import create_channel_app
from bank.common.approval import issue_approval_token
from bank.common.clients import ControlPlaneClient, CoreClient, RecordsClient, ServiceClientError
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.keys import load_egress_keys
from bank.common.servicing import ServicingPayload
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend, StorageTransaction
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.dispatch import SpecialistDispatcher
from bank.orchestrator.server import create_orchestrator_app
from bank.orchestrator.toolset import ServicingToolset
from scripts.register_agents import apply_baseline_to_store, build_specialist_card_dicts
from specialists.close_account.server import create_close_account_app
from tests.conftest import (
    ScriptedLlm,
    a2a_send_rpc,
    agent_key,
    asgi_client,
    call_tool_step,
    customer_headers,
    extract_result,
    running_servicing_stack,
    say_step,
    service_headers,
    specialist_a2a_headers,
    staff_headers,
)


class _FailingFreezeLlm(BaseLlm):
    model: str = "failing-freeze-llm"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del llm_request, stream
        if False:
            yield LlmResponse()
        msg = "Simulated upstream failure mentioning freeze_card"
        raise RuntimeError(msg)


ADDR_VALS: dict[str, Any] = {
    "street": "742 Evergreen Ter",
    "city": "Springfield",
    "state": "IL",
    "zip_code": "62704",
    "replace_mailing": False,
}
CLOSE_VALS: dict[str, Any] = {
    "account_id": "ACC-1001",
    "payout_account_id": "ACC-1002",
    "amount": "5200.00",
    "reason": "voluntary",
}


def _tok(aud: str, sub: str, vals: dict[str, Any], req_id: str, **kw: Any) -> str:
    steps = kw.pop("steps", [{"type": "consent", "at": "2026-01-01T00:00:00Z"}])
    return issue_approval_token(
        aud=aud,
        sub=sub,
        act=aud,
        values=vals,
        steps=steps,
        policy_hash="sha256:test",
        request_id=req_id,
        **kw,
    )


def _core_hdr(
    agent: str, cust: str, tok: str, req_id: str, step: str | None = None
) -> dict[str, str]:
    hdr = {
        **customer_headers(cust),
        HEADER_AGENT_KEY: agent_key(agent),
        HEADER_APPROVAL: tok,
        HEADER_REQUEST_ID: req_id,
        HEADER_CONVERSATION_ID: "conv_core",
    }
    if step is not None:
        hdr[HEADER_IDEMPOTENCY_STEP] = step
    return hdr


@pytest.mark.asyncio
async def test_core_hashes_executed_params_allowed_steps_atomic_tx_and_policy_facts(
    tmp_path: Path,
) -> None:
    """Core hashes executed fields, enforces allowed steps, blocks `already_funded`, and policy
    fetches facts from Core (ignoring spoofed caller facts) while stopping on missing facts.
    """
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        core_client, cp_client = stack.core_client, stack.control_plane_client
        steps = [
            {"type": "consent", "at": "2026-03-16T00:00:00Z"},
            {"type": "otp", "at": "2026-03-16T00:00:05Z"},
        ]
        addr_tok = _tok("address_change", "CUST001", ADDR_VALS, "req_2c_addr", steps=steps)
        addr_hdr = _core_hdr("address_change", "CUST001", addr_tok, "req_2c_addr", "address_change")
        tampered_body = {**ADDR_VALS, "street": "999 Attacker St", "approved_values": ADDR_VALS}
        assert (
            await core_client.post(
                "/customers/CUST001/address", headers=addr_hdr, json=tampered_body
            )
        ).status_code == 403

        bad_tok = _tok("address_change", "CUST001", ADDR_VALS, "req_2c_step", steps=steps)
        bad_hdr = _core_hdr(
            "address_change", "CUST001", bad_tok, "req_2c_step", "arbitrary_step_99"
        )
        assert (
            await core_client.post("/customers/CUST001/address", headers=bad_hdr, json=ADDR_VALS)
        ).status_code == 403

        before_accts = await stack.core_store.backend.select_rows(
            "accounts", where={"customer_id": "CUST002"}
        )
        before_total = sum(float(a["balance"]) for a in before_accts)
        open_vals = {
            "account_type": "savings",
            "initial_deposit": "500.00",
            "funding_account_id": "ACC-2001",
        }
        open_tok = _tok("open_account", "CUST002", open_vals, "req_2c_open")
        open_hdr = _core_hdr("open_account", "CUST002", open_tok, "req_2c_open", "open")
        await core_client.post(
            "/accounts/open", headers=open_hdr, json={**open_vals, "already_funded": True}
        )
        after_accts = await stack.core_store.backend.select_rows(
            "accounts", where={"customer_id": "CUST002"}
        )
        assert sum(float(a["balance"]) for a in after_accts) == pytest.approx(before_total)

        spoof_facts = {"balance": "0.00", "address_changed_days": 365, "reason": "voluntary"}
        appr_resp = await cp_client.post(
            "/approvals",
            headers={**service_headers("orchestrator"), **customer_headers("CUST001")},
            json={
                "request_id": "req_2e_spoof",
                "conversation_id": "conv_2e",
                "customer_id": "CUST001",
                "specialist": "close_account",
                "action": "close_account",
                "values": CLOSE_VALS,
                "facts": spoof_facts,
            },
        )
        assert appr_resp.status_code == 200 and "staff" in appr_resp.json()["required_steps"]
        assert appr_resp.json()["callback_required"] is True

        missing_resp = await cp_client.post(
            "/policy/decide",
            headers=service_headers("orchestrator"),
            json={"action": "close_account", "facts": {}},
        )
        assert missing_resp.status_code == 200 and missing_resp.json()["stopped"] is True


@pytest.mark.asyncio
async def test_form_path_rejects_unapproved_and_rechecks_catalog_before_execute(
    tmp_path: Path,
) -> None:
    """Form path blocks `pending` rows and re-checks catalog status before `execute`."""
    async with running_servicing_stack(
        tmp_path,
        apply_baseline=False,
        otp_generator=lambda: "222333",
        llm=ScriptedLlm([say_step("ok")]),
    ) as stack:
        cp_client, chan_client = stack.control_plane_client, stack.channel_client
        cards = {str(c["name"]): c for c in build_specialist_card_dicts(docker_urls=False)}

        reg_mh = await cp_client.post(
            "/catalog/register",
            headers=service_headers("registrar"),
            json={"card": cards["mail_hold"], "image_digest": "sha256:pending:mail_hold"},
        )
        assert reg_mh.status_code == 200 and reg_mh.json()["status"] == "pending"

        await apply_baseline_to_store(
            stack.control_plane_store,
            internal_cards=[cards["address_change"]],
            image_digest="sha256:ok:address_change",
        )
        hdrs = customer_headers("CUST001")
        conv1 = (await chan_client.post("/conversations", headers=hdrs)).json()["conversation_id"]
        dates = {"start_date": "2026-07-01", "end_date": "2026-07-10"}
        r_pending = await chan_client.post(
            f"/conversations/{conv1}/messages",
            headers=hdrs,
            json={"mode": "form", "skill": "mail_hold", "form_data": dates},
        )
        assert r_pending.json()["status"] != "completed"
        assert await stack.core_store.backend.select_rows("mail_holds") == []

        conv2 = (await chan_client.post("/conversations", headers=hdrs)).json()["conversation_id"]
        r_prep = await chan_client.post(
            f"/conversations/{conv2}/messages",
            headers=hdrs,
            json={"mode": "form", "skill": "address_change", "form_data": ADDR_VALS},
        )
        assert r_prep.json()["status"] == "input_required"
        appr_id = r_prep.json()["approval_card"]["approval_id"]

        susp_resp = await cp_client.post(
            "/catalog/address_change/suspend",
            headers=staff_headers("dana", "risk"),
            json={"reason": "emergency_kill_switch"},
        )
        assert susp_resp.status_code == 200
        await chan_client.post(
            f"/conversations/{conv2}/consent",
            headers=hdrs,
            json={"approval_id": appr_id, "decision": "approve"},
        )
        await chan_client.post(
            f"/conversations/{conv2}/otp",
            headers=hdrs,
            json={"approval_id": appr_id, "code": "222333"},
        )
        primary_addr = await stack.core_store.backend.select_one(
            "addresses", where={"customer_id": "CUST001", "type": "primary"}
        )
        assert primary_addr is not None and primary_addr["street"] != "742 Evergreen Ter"


@pytest.mark.asyncio
async def test_callers_fail_closed_on_service_client_errors_and_missing_artifact(
    tmp_path: Path,
) -> None:
    """`ServiceClientError` propagates across dispatch, toolset, blocked_attempt writes, partial
    card-cancel failure, missing `records_client` startup, and channel missing artifact.
    """
    with pytest.raises(RuntimeError, match="records_client"):
        await CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=None).initialize()
    with pytest.raises(RuntimeError, match="records_client"):
        await ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=None
        ).initialize()

    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        rec_orch = RecordsClient(http_client=stack.records_client, caller_service="orchestrator")
        core_client = CoreClient(http_client=stack.core_client, caller_agent="orchestrator")
        cp_orch = ControlPlaneClient(
            http_client=stack.control_plane_client, caller_service="orchestrator"
        )
        cust_tok = issue_identity_token("CUST001", "customer")

        async def _always_503(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"detail": "down", "code": "service_down"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_always_503), base_url="http://broken"
        ) as broken_http:
            broken_cp = ControlPlaneClient(http_client=broken_http, caller_service="orchestrator")
            broken_core = CoreClient(http_client=broken_http, caller_agent="orchestrator")
            broken_rec = RecordsClient(http_client=broken_http, caller_service="orchestrator")

            def _ts(
                cp_c: ControlPlaneClient = cp_orch,
                co_c: CoreClient = core_client,
                rc_c: RecordsClient = rec_orch,
            ) -> ServicingToolset:
                return ServicingToolset(
                    control_plane_client=cp_c, core_client=co_c, records_client=rc_c
                )

            with pytest.raises(ServiceClientError):
                await _ts(cp_c=broken_cp).fetch_all_catalog()
            with pytest.raises(ServiceClientError):
                await _ts(cp_c=broken_cp)._fetch_approved_catalog()
            with pytest.raises(ServiceClientError):
                await _ts(co_c=broken_core)._fetch_customer_handles(
                    "CUST001", cust_tok, request_id="req_1"
                )

            ctx = type(
                "_Ctx",
                (),
                {"state": {"customer_id": "CUST001", "conversation_id": "c1", "request_id": "r1"}},
            )()
            with pytest.raises(ServiceClientError):
                await (
                    _ts(rc_c=broken_rec)
                    ._build_find_account_tool([], [])
                    .func(description="acct_nonexistent", tool_context=ctx)
                )

            egress_app_broken = create_egress_app(
                records_client=broken_http,
                core_client=stack.core_client,
                control_plane_client=stack.control_plane_client,
            )
            async with asgi_client(egress_app_broken, "http://egress") as egress_broken_http:
                eg_hdr = {
                    HEADER_EGRESS_KEY: load_egress_keys()["orchestrator"],
                    HEADER_IDENTITY: cust_tok,
                }
                eg_resp = await egress_broken_http.post(
                    "/vendor/unallowed_vendor/a2a", headers=eg_hdr, json=a2a_send_rpc({})
                )
                assert eg_resp.status_code in (502, 503)

            with pytest.raises(ServiceClientError):
                await SpecialistDispatcher(
                    control_plane_client=broken_cp, records_client=rec_orch, core_client=core_client
                )._is_vendor_agent("mail_hold")

        real_core_transport = httpx.ASGITransport(app=create_core_app(store=stack.core_store))

        async def _core_fail_card_cancel(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/cancel"):
                return httpx.Response(503, json={"detail": "down", "code": "card_switch_down"})
            return await real_core_transport.handle_async_request(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_core_fail_card_cancel), base_url="http://core"
        ) as flaky_core_http:
            close_app = create_close_account_app(
                core_client=flaky_core_http, records_client=stack.records_client
            )
            async with asgi_client(close_app, "http://close-account") as close_http:
                close_disp = SpecialistDispatcher(
                    control_plane_client=cp_orch,
                    records_client=rec_orch,
                    core_client=core_client,
                    specialist_clients={"close_account": close_http},
                )
                close_tok = _tok(
                    "close_account", "CUST001", CLOSE_VALS, "req_cp", jti="jti_close_partial_1"
                )
                sr_close, _ = await close_disp.call_specialist(
                    agent_name="close_account",
                    agent_url="http://close-account",
                    payload=ServicingPayload(
                        mode="execute", skill="close_account", values=CLOSE_VALS
                    ),
                    identity_token=cust_tok,
                    approval_token=close_tok,
                    request_id="req_cp",
                    conversation_id="conv_close",
                )
                assert (
                    sr_close.status != "completed" and sr_close.code == "card_cancel_failed_partial"
                )
                assert (sr_close.facts or {}).get("handoff_required") is True

        async def _orch_no_artifact(_request: httpx.Request) -> httpx.Response:
            res = {"id": "task_1", "status": {"state": "completed"}, "artifacts": []}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": "rpc_1", "result": res})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_orch_no_artifact), base_url="http://orchestrator"
        ) as orch_empty_http:
            chan_app = create_channel_app(
                store=stack.conversation_store,
                orchestrator_http_client=orch_empty_http,
                control_plane_client=stack.control_plane_client,
                records_client=stack.records_client,
            )
            async with asgi_client(chan_app, "http://channel") as chan_http:
                hdr = {HEADER_IDENTITY: cust_tok}
                conv_id = (await chan_http.post("/conversations", headers=hdr)).json()[
                    "conversation_id"
                ]
                chat_resp = await chan_http.post(
                    f"/conversations/{conv_id}/messages",
                    headers=hdr,
                    json={"message": "Freeze my debit card"},
                )
                assert chat_resp.status_code == 200 and chat_resp.json()["status"] == "failed"


@pytest.mark.asyncio
async def test_transactions_base_exception_protocol_split_no_nesting_and_sqlite_concurrency(
    tmp_path: Path,
) -> None:
    """InMemory rolls back on `BaseException`, `StorageBackend`/`StorageTransaction` are split,
    nested `transaction()` is rejected, and SQLite `BEGIN IMMEDIATE` serializes separate engines.
    """
    mem = InMemoryBackend(CORE_METADATA)
    await mem.initialize()
    assert isinstance(mem, StorageBackend) and not isinstance(mem, StorageTransaction)
    base_c = dict.fromkeys(("username", "full_name", "email", "phone"), "x")
    sample_cust: dict[str, Any] = {
        **base_c,
        "customer_id": "CUST_COMMITTED",
        "last_address_change_days": 99,
    }
    async with mem.transaction() as tx:
        assert isinstance(tx, StorageTransaction) and not isinstance(tx, StorageBackend)
        await tx.insert_row("customers", sample_cust)
    assert await mem.select_one("customers", where={"customer_id": "CUST_COMMITTED"}) is not None

    with pytest.raises(asyncio.CancelledError):
        async with mem.transaction() as tx:
            await tx.insert_row(
                "customers", {**sample_cust, "customer_id": "CUST_DIRTY", "username": "dirty_user"}
            )
            raise asyncio.CancelledError()
    assert await mem.select_one("customers", where={"customer_id": "CUST_DIRTY"}) is None

    async with mem.transaction():
        with pytest.raises(RuntimeError, match=r"[Nn]ested"):
            async with mem.transaction():
                pass

    core_url = f"sqlite+aiosqlite:///{tmp_path / 'core_concurrent.db'}"
    cp_url = f"sqlite+aiosqlite:///{tmp_path / 'cp_concurrent.db'}"
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        rec_c, cp_c, eg_c = stack.records_client, stack.control_plane_client, stack.egress_client
        core_1, core_2 = [
            CoreStore(
                backend=SqlBackend(CORE_METADATA, core_url),
                records_client=rec_c,
                control_plane_client=cp_c,
            )
            for _ in (1, 2)
        ]
        await core_1.initialize()
        await core_2.initialize()

        async with (
            asgi_client(create_core_app(store=core_1), "http://core-1") as ch1,
            asgi_client(create_core_app(store=core_2), "http://core-2") as ch2,
        ):
            cp_1, cp_2 = [
                ControlPlaneStore(
                    backend=SqlBackend(CONTROL_PLANE_METADATA, cp_url),
                    records_client=rec_c,
                    core_client=core_http,
                    egress_client=eg_c,
                    otp_generator=lambda: "654321",
                )
                for core_http in (ch1, ch2)
            ]
            await cp_1.initialize()
            await cp_2.initialize()
            async with (
                asgi_client(create_control_plane_app(store=cp_1), "http://cp-1") as cp_http_1,
                asgi_client(create_control_plane_app(store=cp_2), "http://cp-2") as cp_http_2,
            ):
                cust_hdr = customer_headers("CUST001")
                addr_tok = _tok(
                    "address_change", "CUST001", ADDR_VALS, "req_ra", jti="jti_race_single_use"
                )
                hdr_addr = _core_hdr("address_change", "CUST001", addr_tok, "req_ra")
                r1, r2 = await asyncio.gather(
                    ch1.post("/customers/CUST001/address", headers=hdr_addr, json=ADDR_VALS),
                    ch2.post("/customers/CUST001/address", headers=hdr_addr, json=ADDR_VALS),
                )
                assert sorted([r1.status_code, r2.status_code]) == [200, 409]

                tx_body = {
                    "to_account_id": "ACC-1002",
                    "amount": "100.00",
                    "reason": "voluntary",
                }
                tx_tok = _tok(
                    "close_account",
                    "CUST001",
                    {**CLOSE_VALS, "amount": "100.00"},
                    "req_rt",
                    jti="jti_race_transfer_once",
                    allowed_steps=["transfer"],
                )
                hdr_tx = _core_hdr("close_account", "CUST001", tx_tok, "req_rt")
                t1, t2 = await asyncio.gather(
                    ch1.post("/accounts/ACC-1001/transfer", headers=hdr_tx, json=tx_body),
                    ch2.post("/accounts/ACC-1001/transfer", headers=hdr_tx, json=tx_body),
                )
                assert sorted([t1.status_code, t2.status_code]) == [200, 409]
                a1 = await core_1.backend.select_one("accounts", where={"account_id": "ACC-1001"})
                a2 = await core_1.backend.select_one("accounts", where={"account_id": "ACC-1002"})
                assert a1 is not None and a2 is not None
                assert str(a1["balance"]) == "5100.00" and str(a2["balance"]) == "15100.00"

                appr_json = {
                    "request_id": "req_otp_race",
                    "conversation_id": "conv_otp_race",
                    "customer_id": "CUST001",
                    "action": "address_change",
                    "specialist": "address_change",
                    "values": ADDR_VALS,
                    "facts": {},
                }
                c_resp = await cp_http_1.post(
                    "/approvals",
                    headers={**service_headers("orchestrator"), **cust_hdr},
                    json=appr_json,
                )
                appr_id = c_resp.json()["approval_id"]
                chan_cust_hdr = {**service_headers("channel"), **cust_hdr}
                await cp_http_1.post(
                    f"/approvals/{appr_id}/consent", headers=chan_cust_hdr, json={"accepted": True}
                )
                await cp_http_1.post(
                    f"/approvals/{appr_id}/otp/send",
                    headers=chan_cust_hdr,
                    json={"phone": "555-0101"},
                )
                v_url = f"/approvals/{appr_id}/otp/verify"
                await asyncio.gather(
                    *[
                        c.post(v_url, headers=chan_cust_hdr, json={"code": code})
                        for c, code in (
                            (cp_http_1, "000001"),
                            (cp_http_2, "000002"),
                            (cp_http_1, "000003"),
                        )
                    ]
                )
                row = await cp_1.backend.select_one("approvals", where={"approval_id": appr_id})
                assert row is not None and row["otp_attempts"] == 3 and row["status"] == "locked"

            for store in (cp_1, cp_2, core_1, core_2):
                await store.backend.close()


@pytest.mark.asyncio
async def test_no_demo_fallbacks_keyword_routing_or_request_fault_flags(tmp_path: Path) -> None:
    """No `freeze_card` swallow, `'rate'` keyword routing, fault flags, or duplicate routes."""
    oa_vals = {"account_type": "savings", "initial_deposit": "500.00"}
    rate_llm = ScriptedLlm(
        [call_tool_step("open_account", oa_vals), say_step("Prepared."), say_step("4.10%.")]
    )
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=rate_llm) as stack:
        await stack.core_store.backend.update_rows(
            "accounts", where={"account_id": "ACC-1001"}, values={"balance": "200.00"}
        )
        cp_client, chan_c = stack.control_plane_client, stack.channel_client
        priya_hdr = staff_headers("priya", "ops")
        for path in ("/approvals/appr_x/staff", "/queue/appr_x/decide"):
            assert (
                await cp_client.post(path, headers=priya_hdr, json={"decision": "approve"})
            ).status_code in {404, 405}

        hdrs2 = customer_headers("CUST002")
        cid2 = (await chan_c.post("/conversations", headers=hdrs2)).json()["conversation_id"]
        t1 = await chan_c.post(
            f"/conversations/{cid2}/messages",
            headers=hdrs2,
            json={"message": "Open a savings account with $500"},
        )
        assert t1.json()["status"] == "input_required"
        t2 = await chan_c.post(
            f"/conversations/{cid2}/messages",
            headers=hdrs2,
            json={"message": "What is the interest rate?"},
        )
        assert t2.json().get("handoff") is None

        await stack.control_plane_store.backend.update_rows(
            "catalog",
            where={"name": "mail_hold"},
            values={"name": "card_services", "kind": "vendor", "status": "suspended"},
        )
        orch_err = create_orchestrator_app(
            control_plane_client=cp_client,
            core_client=stack.core_client,
            records_client=stack.records_client,
            llm=_FailingFreezeLlm(),
        )
        async with asgi_client(orch_err, "http://orch-err") as orch_err_client:
            chan_err = create_channel_app(
                store=stack.conversation_store,
                orchestrator_http_client=orch_err_client,
                control_plane_client=cp_client,
                records_client=stack.records_client,
            )
            async with asgi_client(chan_err, "http://chan-err") as chan_err_c:
                hdrs1 = customer_headers("CUST001")
                cid = (await chan_err_c.post("/conversations", headers=hdrs1)).json()[
                    "conversation_id"
                ]
                err_resp = await chan_err_c.post(
                    f"/conversations/{cid}/messages", headers=hdrs1, json={"message": "hello"}
                )
                assert (
                    err_resp.json()["status"] == "failed"
                    and err_resp.json().get("code") == "llm_error"
                )

        ca_client = stack.specialist_clients["close_account"]
        sim_vals = {**CLOSE_VALS, "simulate_close_failure": True}
        base_meta = {
            META_IDENTITY: issue_identity_token("CUST001", "customer"),
            META_REQUEST_ID: "req_ca_sim",
            META_CONVERSATION_ID: "conv_ca_sim",
        }
        prep_rpc = a2a_send_rpc(
            {"mode": "prepare", "skill": "close_account", "values": sim_vals}, base_meta
        )
        prep_res = extract_result(
            (await ca_client.post("/", headers=specialist_a2a_headers(), json=prep_rpc)).json()
        )
        assert prep_res["status"] == "ready"
        exact_vals = prep_res["values"]
        appr_tok = _tok("close_account", "CUST001", exact_vals, "req_ca_sim")
        exec_payload = {
            "mode": "execute",
            "skill": "close_account",
            "values": {**exact_vals, "simulate_close_failure": True},
        }
        exec_rpc = a2a_send_rpc(exec_payload, {**base_meta, META_APPROVAL: appr_tok})
        exec_res = extract_result(
            (await ca_client.post("/", headers=specialist_a2a_headers(), json=exec_rpc)).json()
        )
        assert exec_res["status"] == "completed"


@pytest.mark.asyncio
async def test_bearer_consent_and_agent_audience_token_refused_without_channel_key(
    tmp_path: Path,
) -> None:
    """A-1: Consent/OTP require channel key + bank audience + matching values_hash."""
    from bank.common.identity import AGENT_IDENTITY_AUDIENCE

    async with running_servicing_stack(
        tmp_path, otp_generator=lambda: "334455", with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        cp_c = stack.control_plane_client
        bank_tok = issue_identity_token("CUST001", "customer")
        agent_tok = issue_identity_token("CUST001", "customer", audience=AGENT_IDENTITY_AUDIENCE)

        appr = (
            await cp_c.post(
                "/approvals",
                headers={**service_headers("orchestrator"), HEADER_IDENTITY: agent_tok},
                json={
                    "request_id": "req_a1_bearer",
                    "conversation_id": "conv_a1_bearer",
                    "customer_id": "CUST001",
                    "specialist": "address_change",
                    "action": "address_change",
                    "values": ADDR_VALS,
                },
            )
        ).json()
        appr_id = appr["approval_id"]
        await cp_c.post(
            f"/approvals/{appr_id}/otp/send", headers=service_headers("orchestrator"), json={}
        )

        # Bare customer token (no channel service key) is refused (401).
        assert (
            await cp_c.post(f"/approvals/{appr_id}/consent", headers={HEADER_IDENTITY: bank_tok})
        ).status_code == 401
        assert (
            await cp_c.post(
                f"/approvals/{appr_id}/otp/verify",
                headers={HEADER_IDENTITY: bank_tok},
                json={"code": "334455"},
            )
        ).status_code == 401

        # Orchestrator service key + forwarded customer token is refused (403).
        orch_bank = {**service_headers("orchestrator"), HEADER_IDENTITY: bank_tok}
        assert (
            await cp_c.post(f"/approvals/{appr_id}/consent", headers=orch_bank)
        ).status_code == 403
        assert (
            await cp_c.post(
                f"/approvals/{appr_id}/otp/verify", headers=orch_bank, json={"code": "334455"}
            )
        ).status_code == 403

        # Agent-audience token is refused on consent/OTP even with the channel key (401).
        chan_agent = {**service_headers("channel"), HEADER_IDENTITY: agent_tok}
        assert (
            await cp_c.post(f"/approvals/{appr_id}/consent", headers=chan_agent)
        ).status_code == 401
        assert (
            await cp_c.post(
                f"/approvals/{appr_id}/otp/verify", headers=chan_agent, json={"code": "334455"}
            )
        ).status_code == 401

        # Mismatched values_hash on consent is refused (400); matching hash succeeds (200).
        chan_bank = {**service_headers("channel"), HEADER_IDENTITY: bank_tok}
        bad_hash = await cp_c.post(
            f"/approvals/{appr_id}/consent",
            headers=chan_bank,
            json={"decision": "approve", "values_hash": "0" * 64},
        )
        assert bad_hash.status_code == 400
        ok_consent = await cp_c.post(
            f"/approvals/{appr_id}/consent",
            headers=chan_bank,
            json={"decision": "approve", "values_hash": appr["values_hash"]},
        )
        assert ok_consent.status_code == 200

        # Agent-audience token is still accepted by Core Banking for customer reads.
        facts_r = await stack.core_client.get(
            "/customers/CUST001/facts",
            headers={HEADER_AGENT_KEY: agent_key("orchestrator"), HEADER_IDENTITY: agent_tok},
        )
        assert facts_r.status_code == 200


@pytest.mark.asyncio
async def test_unfunded_open_account_refused_at_core_and_specialist(tmp_path: Path) -> None:
    """A-1: Core Banking and Open Account specialist refuse `open_account` without funding."""
    async with running_servicing_stack(tmp_path, with_gateway=False, llm=ScriptedLlm([])) as stack:
        unfunded_vals = {"account_type": "savings", "initial_deposit": "24999.99"}
        open_tok = _tok("open_account", "CUST001", unfunded_vals, "req_a1_unfunded")
        hdr = _core_hdr("open_account", "CUST001", open_tok, "req_a1_unfunded", "open")

        before_accts = await stack.core_store.backend.select_rows(
            "accounts", where={"customer_id": "CUST001"}
        )
        r_core = await stack.core_client.post("/accounts/open", headers=hdr, json=unfunded_vals)
        assert r_core.status_code == 400
        assert r_core.json()["code"] == "funding_account_required"

        oa_client = stack.specialist_clients["open_account"]
        rpc = a2a_send_rpc(
            {"mode": "execute", "skill": "open_account", "values": unfunded_vals},
            {
                META_IDENTITY: issue_identity_token("CUST001", "customer"),
                META_APPROVAL: open_tok,
                META_REQUEST_ID: "req_a1_unfunded",
                META_CONVERSATION_ID: "conv_a1_unfunded",
            },
        )
        sp_res = extract_result(
            (await oa_client.post("/", headers=specialist_a2a_headers(), json=rpc)).json()
        )
        assert sp_res["status"] == "refused"
        assert sp_res["code"] == "funding_account_required"

        after_accts = await stack.core_store.backend.select_rows(
            "accounts", where={"customer_id": "CUST001"}
        )
        assert len(after_accts) == len(before_accts)


@pytest.mark.asyncio
async def test_stale_policy_facts_escalate_to_staff_and_pending_approval_expires(
    tmp_path: Path,
) -> None:
    """A-2: Re-running policy before token issuance escalates to staff; old approvals expire."""
    async with running_servicing_stack(
        tmp_path, otp_generator=lambda: "778899", with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        # Lower ACC-1001 below $1,000 so initial close_account needs only consent + otp.
        await stack.core_store.backend.update_rows(
            "accounts", where={"account_id": "ACC-1001"}, values={"balance": "900.00"}
        )
        john_hdr = customer_headers("CUST001")
        chan_c = stack.channel_client
        conv_id = (await chan_c.post("/conversations", headers=john_hdr)).json()["conversation_id"]
        close_form = {
            "mode": "form",
            "skill": "close_account",
            "form_data": {
                "account": "checking ending 1001",
                "payout_account": "savings ending 1002",
                "reason": "voluntary",
            },
        }
        r_prep = (
            await chan_c.post(
                f"/conversations/{conv_id}/messages", headers=john_hdr, json=close_form
            )
        ).json()
        card = r_prep["approval_card"]
        assert card["required_steps"] == ["consent", "otp"]
        assert card["callback_required"] is False
        close_appr_id = card["approval_id"]

        # Meanwhile an address change commits on Core -> `address_changed_days` becomes 0.
        addr_tok = _tok("address_change", "CUST001", ADDR_VALS, "req_a2_addr")
        r_addr = await stack.core_client.post(
            "/customers/CUST001/address",
            headers=_core_hdr("address_change", "CUST001", addr_tok, "req_a2_addr"),
            json=ADDR_VALS,
        )
        assert r_addr.status_code == 200

        # Completing consent + OTP on the pending close MUST escalate to staff (no token issued).
        await chan_c.post(
            f"/conversations/{conv_id}/consent",
            headers=john_hdr,
            json={
                "approval_id": close_appr_id,
                "decision": "approve",
                "values_hash": card["values_hash"],
            },
        )
        r_otp = (
            await chan_c.post(
                f"/conversations/{conv_id}/otp",
                headers=john_hdr,
                json={"approval_id": close_appr_id, "code": "778899"},
            )
        ).json()
        assert r_otp["verified"] is True
        assert r_otp["orchestrator"] is None
        escalated = r_otp["approval"]
        assert escalated["status"] == "pending"
        assert "staff" in escalated["required_steps"]
        assert escalated["callback_required"] is True
        assert any("address changed" in r for r in escalated["reasons"])

        acc_still_open = await stack.core_store.backend.select_one(
            "accounts", where={"account_id": "ACC-1001"}
        )
        assert acc_still_open is not None and acc_still_open["status"] == "open"

        # Priya logs a reached call-back and approves -> now finalizes and closes cleanly.
        priya_hdr = staff_headers("priya", "ops")
        assert (
            await stack.control_plane_client.post(
                f"/queue/{close_appr_id}/callback",
                headers=priya_hdr,
                json={"outcome": "reached", "notes": "Confirmed post-move close"},
            )
        ).status_code == 200
        staff_ok = await stack.control_plane_client.post(
            f"/queue/{close_appr_id}/decision", headers=priya_hdr, json={"decision": "approve"}
        )
        assert staff_ok.status_code == 200 and staff_ok.json()["status"] == "approved"

        # Pending approvals older than TTL expire and refuse consent.
        old_appr = (
            await stack.control_plane_client.post(
                "/approvals",
                headers={**service_headers("orchestrator"), **john_hdr},
                json={
                    "request_id": "req_a2_exp",
                    "conversation_id": "conv_a2_exp",
                    "customer_id": "CUST001",
                    "specialist": "address_change",
                    "action": "address_change",
                    "values": ADDR_VALS,
                },
            )
        ).json()
        old_id = old_appr["approval_id"]
        await stack.control_plane_store.backend.update_rows(
            "approvals",
            where={"approval_id": old_id},
            values={"created_at": "2025-01-01T00:00:00Z"},
        )
        exp_resp = await stack.control_plane_client.post(
            f"/approvals/{old_id}/consent",
            headers={**service_headers("channel"), **john_hdr},
            json={"decision": "approve"},
        )
        assert exp_resp.status_code == 400
        exp_row = await stack.control_plane_store.backend.select_one(
            "approvals", where={"approval_id": old_id}
        )
        assert exp_row is not None and exp_row["status"] == "expired"
