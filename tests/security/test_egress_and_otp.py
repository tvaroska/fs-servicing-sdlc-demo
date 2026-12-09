"""Egress Guard route scoping, card ownership, body sanitization, and OTP step-up security tests."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bank.common.approval import issue_approval_token
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    META_IDENTITY,
)
from bank.common.keys import load_egress_keys
from bank.control_plane.catalog import (
    review_catalog_agent,
    second_approve_catalog_agent,
    upload_vendor_card,
)
from scripts.register_agents import apply_baseline_to_store, build_signed_baseline_manifest
from specialists.close_account.server import AGENT_CARD as CLOSE_CARD
from tests.conftest import (
    ScriptedLlm,
    a2a_send_rpc,
    agent_key,
    asgi_client,
    call_tool_step,
    customer_headers,
    read_latest_phone_otp,
    running_servicing_stack,
    say_step,
    service_headers,
    staff_headers,
)
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)


@pytest.mark.asyncio
async def test_control_plane_auth_otp_ownership_hmac_and_redaction(tmp_path: Path) -> None:
    """CP routes require auth; OTP checks ownership, stores HMAC only, and redacts tokens/codes."""
    async with running_servicing_stack(
        tmp_path, otp_generator=lambda: "654321", with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        cp_client = stack.control_plane_client
        sample_appr = {
            "request_id": "req_1",
            "conversation_id": "conv_1",
            "customer_id": "CUST001",
            "specialist": "address_change",
            "action": "address_change",
            "values": {"street": "742 Evergreen Ter"},
        }
        sample_handoff = {
            "request_id": "req_1",
            "customer_id": "CUST001",
            "tag": "handoff",
            "summary": "x",
        }
        unauth_calls: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", "/catalog", None),
            ("GET", "/catalog/approved", None),
            ("GET", "/catalog/revoked-keys", None),
            ("POST", "/catalog/register", {"card": {}, "image_digest": "sha256:x"}),
            ("POST", "/policy/decide", {"action": "mail_hold", "facts": {}}),
            ("POST", "/approvals", sample_appr),
            ("GET", "/approvals/appr_missing", None),
            ("POST", "/approvals/appr_missing/otp/send", {}),
            ("POST", "/approvals/appr_missing/otp/verify", {"code": "123456"}),
            ("POST", "/handoffs", sample_handoff),
        ]
        for method, path, payload in unauth_calls:
            resp = await cp_client.request(method, path, json=payload)
            assert resp.status_code in {401, 403}, f"Unauthenticated {method} {path} accepted"

        addr_vals = {
            "street": "742 Evergreen Ter",
            "city": "Springfield",
            "state": "IL",
            "zip_code": "62704",
            "replace_mailing": False,
        }
        create_resp = await cp_client.post(
            "/approvals",
            headers=service_headers("orchestrator"),
            json={**sample_appr, "request_id": "req_otp_e1", "values": addr_vals},
        )
        assert create_resp.status_code == 200
        approval_id = create_resp.json()["approval_id"]

        send_resp = await cp_client.post(
            f"/approvals/{approval_id}/otp/send",
            headers=service_headers("orchestrator"),
            json={"fixed_code": "999999"},
        )
        assert send_resp.status_code in {200, 422}
        if send_resp.status_code == 200:
            assert "demo_code" not in send_resp.json() and "otp_code" not in send_resp.json()

        stored_row = await stack.control_plane_store.backend.select_one(
            "approvals", where={"approval_id": approval_id}
        )
        assert stored_row is not None and stored_row.get("otp_code") is None
        assert len(str(stored_row.get("otp_hmac") or "")) == 64

        v_url = f"/approvals/{approval_id}/otp/verify"
        chan_hdr = service_headers("channel")
        assert (
            await cp_client.post(
                v_url, headers={**chan_hdr, **customer_headers("CUST002")}, json={"code": "654321"}
            )
        ).status_code == 403

        c_resp = await cp_client.post(
            f"/approvals/{approval_id}/consent",
            headers={**chan_hdr, **customer_headers("CUST001")},
            json={"decision": "approve", "values_hash": stored_row["values_hash"]},
        )
        assert c_resp.status_code == 200 and "token" not in c_resp.json()

        v_resp = await cp_client.post(
            v_url, headers={**chan_hdr, **customer_headers("CUST001")}, json={"code": "654321"}
        )
        assert v_resp.status_code == 200 and v_resp.json()["verified"] is True
        assert "token" not in v_resp.json()

        staff_get = await cp_client.get(
            f"/approvals/{approval_id}", headers=staff_headers("priya", "ops")
        )
        assert staff_get.status_code in {200, 403}
        if staff_get.status_code == 200:
            assert "token" not in staff_get.json()

        queue_get = await cp_client.get("/queue", headers=staff_headers("priya", "ops"))
        assert queue_get.status_code == 200 and "eyJ" not in queue_get.text


@pytest.mark.asyncio
async def test_egress_refuses_unowned_card_token_and_rebuilds_body_from_scratch(
    tmp_path: Path,
) -> None:
    """Egress refuses unowned card tokens before vendor call and strips `contextId` and text."""
    captured_vendor_bodies: list[dict[str, Any]] = []
    vendor_app = FastAPI()

    @vendor_app.post("/")
    async def _mock_vendor(request: Request) -> JSONResponse:
        body = await request.json()
        captured_vendor_bodies.append(body)
        part_data = {"status": "completed", "receipt": {"status": "frozen"}}
        task = {
            "id": "t_vendor_1",
            "status": {"state": "TASK_STATE_COMPLETED"},
            "artifacts": [{"artifactId": "a1", "parts": [{"data": part_data}]}],
        }
        return JSONResponse(
            status_code=200,
            content={"jsonrpc": "2.0", "id": body.get("id", "1"), "result": {"task": task}},
        )

    async with (
        asgi_client(vendor_app, "http://card-vendor") as v_client,
        running_servicing_stack(
            tmp_path,
            apply_baseline=False,
            vendor_clients={"card_services": v_client},
            with_gateway=False,
            llm=ScriptedLlm([]),
        ) as stack,
    ):
        await apply_baseline_to_store(
            stack.control_plane_store,
            internal_cards=[],
            vendor_card=build_python_signed_vendor_card("1"),
        )
        cust1_tok = issue_identity_token("CUST001", "customer")
        egress_hdrs = {
            HEADER_EGRESS_KEY: load_egress_keys()["orchestrator"],
            HEADER_IDENTITY: cust1_tok,
            HEADER_REQUEST_ID: "req_2g",
            HEADER_CONVERSATION_ID: "conv_secret_internal_123",
        }
        bad_rpc = a2a_send_rpc(
            {"mode": "execute", "skill": "freeze_card", "values": {"card_token": "tok_cc_unowned"}},
            {META_IDENTITY: cust1_tok},
            rpc_id=str(uuid.uuid4()),
            message_id=str(uuid.uuid4()),
            context_id="conv_secret_internal_123",
            text="freeze my friend's card please",
        )
        r_bad = await stack.egress_client.post(
            "/vendor/card_services/a2a", json=bad_rpc, headers=egress_hdrs
        )
        assert r_bad.status_code == 403 and captured_vendor_bodies == []

        good_rpc = a2a_send_rpc(
            {"mode": "execute", "skill": "freeze_card", "values": {"card_token": "tok_cc_4821"}},
            {META_IDENTITY: cust1_tok, "extra_secret": "leak"},
            rpc_id=str(uuid.uuid4()),
            message_id=str(uuid.uuid4()),
            context_id="conv_secret_internal_123",
            text="confidential customer narrative",
        )
        r_good = await stack.egress_client.post(
            "/vendor/card_services/a2a", json=good_rpc, headers=egress_hdrs
        )
        assert r_good.status_code == 200 and len(captured_vendor_bodies) == 1
        sent = captured_vendor_bodies[0]
        sent_json = json.dumps(sent)
        assert "contextId" not in sent_json and "conv_secret_internal_123" not in sent_json
        assert "confidential customer narrative" not in sent_json
        sent_parts = sent["params"]["message"]["parts"]
        assert len(sent_parts) == 1 and "text" not in sent_parts[0]


@pytest.mark.asyncio
async def test_records_evidence_purge_redacted_otp_per_request_sanctions_and_fund(
    tmp_path: Path,
) -> None:
    """Records stamps versions server-side, signs `retention_purges`, redacts OTP codes in notices,
    scopes OTP reuse per request, screens Core sanctions, and refuses `fund` after `open`.
    """
    async with running_servicing_stack(
        tmp_path, otp_generator=lambda: "789012", with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        rec_http = stack.records_client
        rec_store = stack.records_store
        cp_http = stack.control_plane_client
        core_http = stack.core_client

        ev_resp = await rec_http.post(
            "/events",
            headers=service_headers("orchestrator"),
            json={
                "request_id": "req_ver_1",
                "conversation_id": "conv_ver_1",
                "type": "request_started",
                "data": {"message": "hi"},
                "versions": {"policy_hash": "forged_policy_hash", "model_upstream": "forged"},
            },
        )
        assert ev_resp.status_code == 200
        assert ev_resp.json()["versions"]["policy_hash"] != "forged_policy_hash"
        assert ev_resp.json()["versions"]["model_upstream"] != "forged"

        await rec_store.log_model_call(
            {
                "request_id": "req_old",
                "conversation_id": "conv_old",
                "trace_id": "tr_old",
                "agent": "orchestrator",
                "model_alias": "fs-default",
                "model_upstream": "scripted/scripted-banking-v1",
                "prompt_messages": [{"role": "user", "content": "old prompt"}],
                "response_text": "old resp",
                "tool_calls": [],
                "status": "ok",
            }
        )
        old_ts = (datetime.now(UTC) - timedelta(days=95)).isoformat().replace("+00:00", "Z")
        await rec_store.backend.update_rows("model_calls", where={"id": 1}, values={"at": old_ts})
        purge_resp = await rec_http.post(
            "/retention/purge", headers=service_headers("control_plane")
        )
        assert purge_resp.status_code == 200
        purge_rows = await rec_store.backend.select_rows("retention_purges")
        assert len(purge_rows) == 1 and purge_rows[0].get("row_hash") and purge_rows[0].get("sig")

        await rec_store.backend.update_rows(
            "retention_purges", where={"id": purge_rows[0]["id"]}, values={"purged_count": 999}
        )
        assert (await rec_store.verify_all())["valid"] is False
        await rec_store.backend.update_rows(
            "retention_purges", where={"id": purge_rows[0]["id"]}, values={"purged_count": 1}
        )

        cust1_hdr = customer_headers("CUST001")
        chan_cust1 = {**service_headers("channel"), **cust1_hdr}
        orch_cust1 = {**service_headers("orchestrator"), **cust1_hdr}

        async def _post_appr(
            req_id: str,
            action: str,
            vals: dict[str, Any],
            planned_actions: list[str] | None = None,
        ) -> Any:
            return await cp_http.post(
                "/approvals",
                headers=orch_cust1,
                json={
                    "request_id": req_id,
                    "conversation_id": "conv_shared_window",
                    "customer_id": "CUST001",
                    "action": action,
                    "specialist": action,
                    "values": vals,
                    "facts": {},
                    "planned_actions": planned_actions or [],
                },
            )

        ap1 = await _post_appr(
            "req_otp_w1",
            "address_change",
            {"street": "10 Main St", "city": "Springfield", "state": "IL"},
            planned_actions=["address_change", "close_account"],
        )
        ap1_json = ap1.json()
        ap1_id = ap1_json["approval_id"]
        await cp_http.post(
            f"/approvals/{ap1_id}/consent",
            headers=chan_cust1,
            json={"decision": "approve", "values_hash": ap1_json["values_hash"]},
        )
        await cp_http.post(
            f"/approvals/{ap1_id}/otp/send",
            headers=chan_cust1,
            json={},
        )
        rec_notices = await rec_store.list_notices(customer_id="CUST001")
        assert "789012" not in rec_notices[-1]["body"]
        assert "code sent to phone ending 0101" in rec_notices[-1]["body"].lower()

        v_ok = await cp_http.post(
            f"/approvals/{ap1_id}/otp/verify", headers=chan_cust1, json={"code": "789012"}
        )
        assert v_ok.status_code == 200 and v_ok.json()["approval_status"] == "approved"

        close_vals = {
            "account_id": "ACC-1001",
            "payout_account_id": "ACC-1002",
            "reason": "voluntary",
        }
        ap_same = await _post_appr("req_otp_w1", "close_account", close_vals)
        assert "otp" in {s["type"] for s in ap_same.json()["completed_steps"]}

        ap_new = await _post_appr("req_otp_w2_different_request", "close_account", close_vals)
        assert "otp" not in {s["type"] for s in ap_new.json()["completed_steps"]}

        await stack.core_store.backend.update_rows(
            "customers", where={"customer_id": "CUST003"}, values={"full_name": "Viktor Dragunov"}
        )
        sanc_resp = await cp_http.post(
            "/policy/decide",
            headers={**service_headers("orchestrator"), **customer_headers("CUST003")},
            json={
                "request_id": "req_sanc_override",
                "conversation_id": "conv_sanc",
                "customer_id": "CUST003",
                "action": "open_account",
                "values": {"account_type": "savings", "initial_deposit": "500.00"},
                "facts": {"sanctions_hit": False, "deposit": "500.00"},
            },
        )
        assert sanc_resp.json()["stopped"] is True
        assert "sanctions" in str(sanc_resp.json()["reasons"]).lower()

        open_values = {
            "account_type": "savings",
            "initial_deposit": "500.00",
            "funding_account_id": "ACC-1001",
        }
        open_token = issue_approval_token(
            aud="open_account",
            sub="CUST001",
            act="open_account",
            values=open_values,
            steps=[{"type": "consent", "at": "2026-01-01T00:00:00Z"}],
            policy_hash="test_hash",
            request_id="req_fund_order",
            jti="jti_open_before_fund",
            allowed_steps=["fund", "open"],
        )
        open_headers = {
            **cust1_hdr,
            HEADER_AGENT_KEY: agent_key("open_account"),
            HEADER_APPROVAL: open_token,
            HEADER_IDEMPOTENCY_STEP: "open",
            HEADER_REQUEST_ID: "req_fund_order",
            HEADER_CONVERSATION_ID: "conv_fund_order",
        }
        assert (
            await core_http.post("/accounts/open", headers=open_headers, json=open_values)
        ).status_code == 200
        fund_hdr = {**open_headers, HEADER_IDEMPOTENCY_STEP: "fund"}
        assert (
            await core_http.post("/accounts/open/fund", headers=fund_hdr, json=open_values)
        ).status_code == 409


@pytest.mark.asyncio
async def test_otp_goes_via_egress_to_phone_simulator_with_separate_device_login(
    tmp_path: Path,
) -> None:
    """OTP codes leave through egress to `John's phone` simulator with separate PIN device login."""
    addr_vals = {
        "street": "742 Evergreen Ter",
        "city": "Springfield",
        "state": "IL",
        "zip_code": "62704",
    }
    prop_vals = {**addr_vals, "replace_mailing": False}
    addr_llm = ScriptedLlm(
        [
            call_tool_step("check_address", addr_vals),
            call_tool_step("propose_change", prop_vals),
            say_step("Prepared address update."),
        ]
    )
    orch_llm = ScriptedLlm([call_tool_step("address_change", prop_vals), say_step("Ok.")])
    async with running_servicing_stack(
        tmp_path,
        apply_baseline=False,
        otp_generator=lambda: "482917",
        addr_llm=addr_llm,
        llm=orch_llm,
        with_gateway=False,
    ) as stack:
        baseline = build_signed_baseline_manifest(vendor_card=build_python_signed_vendor_card("1"))
        assert (
            await stack.control_plane_client.post(
                "/catalog/baseline", headers=service_headers("registrar"), json=baseline
            )
        ).status_code == 200

        john_tok = issue_identity_token("CUST001", "customer")
        john_hdr = {HEADER_IDENTITY: john_tok}
        chan_c = stack.channel_client
        conv_id = (await chan_c.post("/conversations", headers=john_hdr)).json()["conversation_id"]
        msg_body = {"message": "Change my address to 742 Evergreen Ter, Springfield, IL 62704"}
        turn = (
            await chan_c.post(f"/conversations/{conv_id}/messages", headers=john_hdr, json=msg_body)
        ).json()
        appr_id = turn["approval_card"]["approval_id"]
        consent_body = {
            "approval_id": appr_id,
            "decision": "approve",
            "values_hash": turn["approval_card"]["values_hash"],
        }
        assert (
            await chan_c.post(
                f"/conversations/{conv_id}/consent", headers=john_hdr, json=consent_body
            )
        ).status_code == 200

        assert (
            await stack.control_plane_client.get("/phone-outbox", headers=john_hdr)
        ).status_code == 404
        appr_row = await stack.control_plane_store.backend.select_one(
            "approvals", where={"approval_id": appr_id}
        )
        assert appr_row is not None and "482917" not in json.dumps(appr_row)
        assert appr_row.get("otp_hmac")
        assert "482917" not in (await chan_c.get("/phone", headers=john_hdr)).text
        assert "482917" not in (await chan_c.get("/notices", headers=john_hdr)).text

        home_html = await stack.phone_client.get("/")
        assert home_html.status_code == 200 and "John's phone" in home_html.text
        spoof_cookie = {HEADER_IDENTITY: john_tok, "Cookie": f"fs_identity={john_tok}"}
        assert (
            await stack.phone_client.get("/device/messages", headers=spoof_cookie)
        ).status_code == 401

        dev_login = await stack.phone_client.post(
            "/device/login", json={"phone": "555-0101", "pin": "0101"}
        )
        assert dev_login.status_code == 200
        dev_cookie = dev_login.cookies.get("phone_device_session")
        assert dev_cookie
        dev_msgs = await stack.phone_client.get(
            "/device/messages", headers={"Cookie": f"phone_device_session={dev_cookie}"}
        )
        code_match = re.search(r"\b(\d{6})\b", dev_msgs.json()["messages"][-1]["body"])
        assert code_match is not None and code_match.group(1) == "482917"

        outside_rows = await stack.records_store.backend.select_rows("outside_calls")
        sms_outside = [r for r in outside_rows if r["destination"] == "sms:phone_simulator"]
        assert len(sms_outside) == 1 and "482917" not in json.dumps(sms_outside[0])

        verify_res = await chan_c.post(
            f"/conversations/{conv_id}/otp",
            headers=john_hdr,
            json={"approval_id": appr_id, "code": code_match.group(1)},
        )
        assert verify_res.status_code == 200 and verify_res.json()["verified"] is True


@pytest.mark.asyncio
async def test_egress_route_scoping_and_reconciliation_catalog_and_outside_calls(
    tmp_path: Path,
) -> None:
    """Egress scopes destinations per route (`records`/`auditor` reconciliation only; `orchestrator`
    A2A only), verifies catalog `approved` status, and writes `outside_calls`.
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
        eg_client = stack.egress_client
        egress_keys = load_egress_keys()
        john_tok = issue_identity_token("CUST001", "customer")

        await upload_vendor_card(
            cp_store,
            card=build_python_signed_vendor_card("1"),
            staff_id="dana",
            request_id="req_p31_up",
        )
        assert (
            await eg_client.get(
                "/vendor/card_services/reconciliation",
                headers={HEADER_EGRESS_KEY: egress_keys["records"]},
            )
        ).status_code == 403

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

        a2a_body = a2a_send_rpc(
            {"mode": "prepare", "skill": "freeze_card", "values": {"card_token": "tok_cc_4821"}},
            {
                "fs.identity": john_tok,
                "fs.request_id": "req_p31_a2a",
                "fs.conversation_id": "conv_p31_a2a",
            },
        )
        for non_a2a_caller in ("records", "auditor"):
            assert (
                await eg_client.post(
                    "/vendor/card_services/a2a",
                    headers={HEADER_EGRESS_KEY: egress_keys[non_a2a_caller]},
                    json=a2a_body,
                )
            ).status_code == 403

        assert (
            await eg_client.get(
                "/vendor/card_services/reconciliation",
                headers={HEADER_EGRESS_KEY: egress_keys["orchestrator"]},
            )
        ).status_code == 403

        outside_before = len(await stack.records_store.backend.select_rows("outside_calls"))
        r_ok = await eg_client.get(
            "/vendor/card_services/reconciliation",
            headers={
                HEADER_EGRESS_KEY: egress_keys["records"],
                HEADER_REQUEST_ID: "req_reconciliation",
            },
        )
        assert r_ok.status_code == 200
        outside_after = await stack.records_store.backend.select_rows("outside_calls")
        assert len(outside_after) == outside_before + 1
        assert outside_after[-1]["source_agent"] == "records"


@pytest.mark.asyncio
async def test_partial_card_cancel_handoff_uses_valid_tag_end_to_end(tmp_path: Path) -> None:
    """Partial card-cancel failure in `close_account` opens a handoff with valid `handoff` tag."""

    def _wrap_cancel_failing_core(real_core_app: Any) -> Any:
        async def _asgi(scope: Any, receive: Any, send: Any) -> None:
            if (
                scope.get("type") == "http"
                and scope.get("method") == "POST"
                and str(scope.get("path") or "").endswith("/cancel")
            ):
                err = {"code": "card_processor_down", "message": "Card processor timeout"}
                await JSONResponse(status_code=500, content=err)(scope, receive, send)
                return
            await real_core_app(scope, receive, send)

        return _asgi

    close_args = {
        "account": "checking ending 1001",
        "payout_account": "savings ending 1002",
        "reason": "voluntary",
    }
    orch_llm = ScriptedLlm([call_tool_step("close_account", close_args), say_step("Prepared.")])
    async with running_servicing_stack(
        tmp_path,
        apply_baseline=False,
        core_asgi_override=_wrap_cancel_failing_core,
        with_gateway=False,
        llm=orch_llm,
    ) as stack:
        await apply_baseline_to_store(stack.control_plane_store, internal_cards=[CLOSE_CARD])
        john_hdr = customer_headers("CUST001")
        priya_hdr = staff_headers("priya", "ops")
        conv_id = (await stack.channel_client.post("/conversations", headers=john_hdr)).json()[
            "conversation_id"
        ]
        r1 = (
            await stack.channel_client.post(
                f"/conversations/{conv_id}/messages",
                headers=john_hdr,
                json={"message": "Close my checking account"},
            )
        ).json()
        appr_id = r1["approval_card"]["approval_id"]

        await stack.channel_client.post(
            f"/conversations/{conv_id}/consent",
            headers=john_hdr,
            json={
                "approval_id": appr_id,
                "decision": "approve",
                "values_hash": r1["approval_card"]["values_hash"],
            },
        )
        otp_code = await read_latest_phone_otp(stack.phone_client)
        await stack.channel_client.post(
            f"/conversations/{conv_id}/otp",
            headers=john_hdr,
            json={"approval_id": appr_id, "code": otp_code},
        )
        await stack.control_plane_client.post(
            f"/queue/{appr_id}/callback",
            headers=priya_hdr,
            json={"outcome": "reached", "notes": "Verified John"},
        )
        await stack.control_plane_client.post(
            f"/queue/{appr_id}/decision", headers=priya_hdr, json={"decision": "approve"}
        )

        upd = (
            await stack.channel_client.get(f"/conversations/{conv_id}/updates", headers=john_hdr)
        ).json()
        assert upd["updates"]
        resumed = upd["updates"][-1]["payload"]
        assert resumed["status"] == "stopped" and resumed["handoff"]["tag"] == "handoff"
        q_resp = (await stack.control_plane_client.get("/queue", headers=priya_hdr)).json()
        assert any(h["handoff_id"] == resumed["handoff"]["handoff_id"] for h in q_resp["handoffs"])


@pytest.mark.asyncio
async def test_vendor_token_replay_refused_at_egress_with_blocked_attempt(tmp_path: Path) -> None:
    """S-3: Egress consumes each vendor approval token `(jti, skill)` once and blocks replays."""
    import asyncio

    from bank.common.ids import META_APPROVAL

    vendor_app, _, vendor_executes = create_recorded_card_vendor_app(version="2.0.0")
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
            card=build_python_signed_vendor_card("2"),
            staff_id="dana",
            request_id="req_s3_up",
        )
        await review_catalog_agent(
            cp_store,
            name="card_services",
            reviewer_id="dana",
            decision="approve",
            data_scopes={
                "freeze_card": ["card_token"],
                "replace_card": ["card_token", "mailing_address"],
            },
        )
        await second_approve_catalog_agent(
            cp_store, name="card_services", approver_id="coo", decision="approve"
        )

        john_tok = issue_identity_token("CUST001", "customer")
        replace_vals = {
            "card_token": "tok_cc_4821",
            "mailing_address": "742 Evergreen Ter, Springfield, IL 62704",
        }
        appr_tok = issue_approval_token(
            aud="card_services",
            sub="CUST001",
            act="replace_card",
            values=replace_vals,
            steps=[
                {"type": "consent", "at": "2026-11-28T00:00:00Z"},
                {"type": "otp", "at": "2026-11-28T00:00:05Z"},
            ],
            policy_hash=cp_store.policy.policy_hash,
            request_id="req_s3_replay",
            jti="appr_s3_single_use",
        )
        eg_hdrs = {
            HEADER_EGRESS_KEY: load_egress_keys()["orchestrator"],
            HEADER_IDENTITY: john_tok,
            HEADER_REQUEST_ID: "req_s3_replay",
            HEADER_CONVERSATION_ID: "conv_s3_replay",
        }
        rpc = a2a_send_rpc(
            {"mode": "execute", "skill": "replace_card", "values": replace_vals},
            {META_IDENTITY: john_tok, META_APPROVAL: appr_tok},
        )

        # Three concurrent attempts with the same approval token execute only once.
        r1, r2, r3 = await asyncio.gather(
            stack.egress_client.post("/vendor/card_services/a2a", headers=eg_hdrs, json=rpc),
            stack.egress_client.post("/vendor/card_services/a2a", headers=eg_hdrs, json=rpc),
            stack.egress_client.post("/vendor/card_services/a2a", headers=eg_hdrs, json=rpc),
        )
        statuses = sorted([r1.status_code, r2.status_code, r3.status_code])
        assert statuses == [200, 409, 409]
        assert len(vendor_executes) == 1

        # Sequential replay after completion is also refused with `replayed_approval_token`.
        r4 = await stack.egress_client.post("/vendor/card_services/a2a", headers=eg_hdrs, json=rpc)
        assert r4.status_code == 409
        assert r4.json()["code"] == "replayed_approval_token"
        assert len(vendor_executes) == 1

        tl = await stack.records_store.get_request_timeline("req_s3_replay", viewer_role="auditor")
        blocked = [
            e
            for e in tl["events"]
            if e["type"] == "blocked_attempt" and e["data"].get("code") == "replayed_approval_token"
        ]
        assert len(blocked) == 3


@pytest.mark.asyncio
async def test_otp_single_use_and_rejected_approval_refused(tmp_path: Path) -> None:
    """A-3: OTP clears on success, writes `otp_verified`, and cannot verify twice or on rejected."""
    async with running_servicing_stack(
        tmp_path, otp_generator=lambda: "314159", with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        cp_http = stack.control_plane_client
        orch_cust1 = {**service_headers("orchestrator"), **customer_headers("CUST001")}
        chan_cust1 = {**service_headers("channel"), **customer_headers("CUST001")}

        # Close account stays pending (awaiting staff) after consent + OTP.
        appr_resp = await cp_http.post(
            "/approvals",
            headers=orch_cust1,
            json={
                "request_id": "req_a3_single",
                "conversation_id": "conv_a3_single",
                "customer_id": "CUST001",
                "specialist": "close_account",
                "action": "close_account",
                "values": {
                    "account_id": "ACC-1001",
                    "payout_account_id": "ACC-1002",
                    "reason": "voluntary",
                },
            },
        )
        assert appr_resp.status_code == 200
        appr_id = appr_resp.json()["approval_id"]

        assert (
            await cp_http.post(f"/approvals/{appr_id}/otp/send", headers=orch_cust1, json={})
        ).status_code == 200
        v1 = await cp_http.post(
            f"/approvals/{appr_id}/otp/verify", headers=chan_cust1, json={"code": "314159"}
        )
        assert v1.status_code == 200 and v1.json()["verified"] is True

        row = await stack.control_plane_store.backend.select_one(
            "approvals", where={"approval_id": appr_id}
        )
        assert row is not None and row["otp_hmac"] is None and row["otp_expires_at"] is None

        # Second verify with the exact same code MUST fail (single-use).
        v2 = await cp_http.post(
            f"/approvals/{appr_id}/otp/verify", headers=chan_cust1, json={"code": "314159"}
        )
        assert v2.status_code == 409

        # Ledger recorded `otp_verified`.
        tl = await stack.records_store.get_request_timeline("req_a3_single", viewer_role="auditor")
        assert any(e["type"] == "otp_verified" for e in tl["events"])

        # Rejected approval cannot verify OTP.
        appr2 = (
            await cp_http.post(
                "/approvals",
                headers=orch_cust1,
                json={
                    "request_id": "req_a3_rej",
                    "conversation_id": "conv_a3_rej",
                    "customer_id": "CUST001",
                    "specialist": "address_change",
                    "action": "address_change",
                    "values": {
                        "street": "10 Main St",
                        "city": "Springfield",
                        "state": "IL",
                        "zip_code": "62704",
                        "replace_mailing": False,
                    },
                },
            )
        ).json()
        appr2_id = appr2["approval_id"]
        assert (
            await cp_http.post(f"/approvals/{appr2_id}/otp/send", headers=orch_cust1, json={})
        ).status_code == 200
        assert (
            await cp_http.post(
                f"/approvals/{appr2_id}/consent",
                headers=chan_cust1,
                json={"decision": "reject", "values_hash": appr2["values_hash"]},
            )
        ).status_code == 200
        v_rej = await cp_http.post(
            f"/approvals/{appr2_id}/otp/verify", headers=chan_cust1, json={"code": "314159"}
        )
        assert v_rej.status_code == 409


@pytest.mark.asyncio
async def test_customer_lockout_blocks_fresh_approvals_and_right_code_after_lock(
    tmp_path: Path,
) -> None:
    """A-3 & T-4 (`otp.py:213`): Failed OTPs accumulate per customer and lock fresh approvals."""
    async with running_servicing_stack(
        tmp_path, otp_generator=lambda: "271828", with_gateway=False, llm=ScriptedLlm([])
    ) as stack:
        cp_http = stack.control_plane_client
        orch_cust2 = {**service_headers("orchestrator"), **customer_headers("CUST002")}
        chan_cust2 = {**service_headers("channel"), **customer_headers("CUST002")}

        async def _mk_addr(req_id: str) -> str:
            r = await cp_http.post(
                "/approvals",
                headers=orch_cust2,
                json={
                    "request_id": req_id,
                    "conversation_id": f"conv_{req_id}",
                    "customer_id": "CUST002",
                    "specialist": "address_change",
                    "action": "address_change",
                    "values": {
                        "street": "20 Oak St",
                        "city": "Springfield",
                        "state": "IL",
                        "zip_code": "62704",
                        "replace_mailing": False,
                    },
                },
            )
            assert r.status_code == 200
            return str(r.json()["approval_id"])

        ap1 = await _mk_addr("req_lock_1")
        ap2 = await _mk_addr("req_lock_2")
        ap3 = await _mk_addr("req_lock_3")
        assert (
            await cp_http.post(f"/approvals/{ap1}/otp/send", headers=orch_cust2, json={})
        ).status_code == 200
        assert (
            await cp_http.post(f"/approvals/{ap2}/otp/send", headers=orch_cust2, json={})
        ).status_code == 200

        # 2 wrong attempts on ap1 + 1 wrong attempt on ap2 -> customer-level lockout on 3rd strike!
        r1 = (
            await cp_http.post(
                f"/approvals/{ap1}/otp/verify", headers=chan_cust2, json={"code": "000001"}
            )
        ).json()
        assert r1["tries_left"] == 2
        r2 = (
            await cp_http.post(
                f"/approvals/{ap1}/otp/verify", headers=chan_cust2, json={"code": "000002"}
            )
        ).json()
        assert r2["tries_left"] == 1
        r3 = (
            await cp_http.post(
                f"/approvals/{ap2}/otp/verify", headers=chan_cust2, json={"code": "000003"}
            )
        ).json()
        assert r3["locked"] is True and r3["status"] == "locked"

        # Submitting the RIGHT code on ap1 (or ap2) after lockout MUST still fail locked.
        r_right_locked = (
            await cp_http.post(
                f"/approvals/{ap1}/otp/verify", headers=chan_cust2, json={"code": "271828"}
            )
        ).json()
        assert r_right_locked["verified"] is False and r_right_locked["locked"] is True

        # Fresh approval ap3 cannot send a new OTP or accept guesses after customer lockout.
        s3 = await cp_http.post(f"/approvals/{ap3}/otp/send", headers=orch_cust2, json={})
        assert s3.status_code == 400
        v3 = (
            await cp_http.post(
                f"/approvals/{ap3}/otp/verify", headers=chan_cust2, json={"code": "271828"}
            )
        ).json()
        assert v3["verified"] is False and v3["locked"] is True
