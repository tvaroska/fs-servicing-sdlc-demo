"""Failing-first HTTP regression tests for Pass E3 Part 3 (Remaining Correctness)."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.events import AuditEventCreate
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_EGRESS_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    HEADER_SERVICE_KEY,
)
from bank.common.keys import REPO_ROOT, load_egress_keys, load_service_keys
from bank.common.servicing import ServicingPayload
from bank.common.store import InMemoryBackend
from bank.control_plane.catalog import (
    review_catalog_agent,
    second_approve_catalog_agent,
    upload_vendor_card,
)
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.server import create_orchestrator_app
from bank.records.auditor import evaluate_audit_bundle
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.register_agents import apply_baseline_to_store
from specialists.address_change.server import create_address_change_app
from specialists.close_account.server import (
    AGENT_CARD as CLOSE_CARD,
)
from specialists.close_account.server import (
    create_close_account_app,
)
from specialists.close_account.workflow import build_close_account_workflow
from specialists.mail_hold.server import create_mail_hold_app
from specialists.open_account.graph import build_open_account_graph
from specialists.open_account.server import create_open_account_app
from tests.conftest import (
    make_sync_cp_client,
    read_latest_phone_otp,
    wired_model_gateway,
    wired_phone_egress,
)
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)
from tests.regression._probe_reference import ScriptedLlm, call_tool_step, say_step


@pytest.mark.asyncio
async def test_e3_p3_1_egress_route_scoping_and_reconciliation_catalog_and_outside_calls(
    tmp_path: Path,
) -> None:
    """Part 3.1: Egress scopes destinations per route (`records` & `auditor` reach only
    `/vendor/{agent}/reconciliation`; `orchestrator` reaches only `/vendor/{agent}/a2a`),
    and reconciliation checks catalog status (`approved`) and writes an `outside_calls` row.
    """
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    vendor_app, _, _ = create_recorded_card_vendor_app(version="1.0.0")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        core_store = CoreStore(
            backend=InMemoryBackend(CORE_METADATA), records_client=rec_client
        )
        await core_store.initialize(seed=True)
        core_app = create_core_app(store=core_store)

        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        v1_card = build_python_signed_vendor_card("1")
        # Upload v1_card in PENDING state first (not yet approved!)
        await upload_vendor_card(
            cp_store, card=v1_card, staff_id="dana", request_id="req_p31_up"
        )
        cp_app = create_control_plane_app(store=cp_store)

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
            ) as cp_client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client,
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
            egress_keys = load_egress_keys()
            john_tok = issue_identity_token("CUST001", "customer")

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=egress_app), base_url="http://egress"
            ) as eg_client:
                # 1. Reconciliation must fail 403 while vendor is still `pending`
                r_pending = await eg_client.get(
                    "/vendor/card_services/reconciliation",
                    headers={HEADER_EGRESS_KEY: egress_keys["records"]},
                )
                assert r_pending.status_code == 403

                # Approve card_services via four-eyes
                await review_catalog_agent(
                    cp_store,
                    name="card_services",
                    reviewer_id="dana",
                    decision="approve",
                    data_scopes={"freeze_card": ["card_token"]},
                )
                await second_approve_catalog_agent(
                    cp_store,
                    name="card_services",
                    approver_id="coo",
                    decision="approve",
                )

                # 2. `records` and `auditor` keys are rejected on `/vendor/card_services/a2a`
                a2a_body = {
                    "jsonrpc": "2.0",
                    "id": "1",
                    "method": "SendMessage",
                    "params": {
                        "message": {
                            "messageId": "m1",
                            "role": "ROLE_USER",
                            "parts": [
                                {
                                    "data": {
                                        "mode": "prepare",
                                        "skill": "freeze_card",
                                        "values": {"card_token": "tok_cc_4821"},
                                    }
                                }
                            ],
                        },
                        "metadata": {
                            "fs.identity_token": john_tok,
                            "fs.request_id": "req_p31_a2a",
                            "fs.conversation_id": "conv_p31_a2a",
                        },
                    },
                }
                for non_a2a_caller in ("records", "auditor"):
                    r_forbid = await eg_client.post(
                        "/vendor/card_services/a2a",
                        headers={HEADER_EGRESS_KEY: egress_keys[non_a2a_caller]},
                        json=a2a_body,
                    )
                    assert r_forbid.status_code == 403, (
                        f"{non_a2a_caller} key must not reach /vendor/card_services/a2a"
                    )

                # 3. `orchestrator` key is rejected on `/vendor/card_services/reconciliation`
                r_orch_recon = await eg_client.get(
                    "/vendor/card_services/reconciliation",
                    headers={HEADER_EGRESS_KEY: egress_keys["orchestrator"]},
                )
                assert r_orch_recon.status_code == 403

                # 4. `records` key succeeds on reconciliation and logs `outside_calls`
                outside_before = len(await rec_store.backend.select_rows("outside_calls"))
                r_ok = await eg_client.get(
                    "/vendor/card_services/reconciliation",
                    headers={
                        HEADER_EGRESS_KEY: egress_keys["records"],
                        HEADER_REQUEST_ID: "req_reconciliation",
                    },
                )
                assert r_ok.status_code == 200
                outside_after = await rec_store.backend.select_rows("outside_calls")
                assert len(outside_after) == outside_before + 1
                assert outside_after[-1]["source_agent"] == "records"

        await cp_store.close()
        await core_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_e3_p3_2_records_service_key_revocation_fails_closed_503(tmp_path: Path) -> None:
    """Part 3.2: `records` returns HTTP `503` when `/catalog/revoked-keys` lookup fails."""
    broken_cp = FastAPI()

    @broken_cp.get("/catalog/revoked-keys")
    async def _broken_revoked() -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "Control plane DB down"})

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=broken_cp), base_url="http://broken-cp"
    ) as broken_cp_client:
        rec_app = create_records_app(
            store=rec_store, control_plane_client=broken_cp_client
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            orch_svc_key = load_service_keys()["orchestrator"]
            resp = await rec_client.post(
                "/events",
                headers={HEADER_SERVICE_KEY: orch_svc_key},
                json=AuditEventCreate(
                    request_id="req_p32",
                    conversation_id="conv_p32",
                    type="request_started",
                    data={"channel": "web"},
                ).model_dump(mode="json"),
            )
            assert resp.status_code == 503
    await rec_store.close()


@pytest.mark.asyncio
async def test_e3_p3_3_separate_anchor_writer_key_readonly_records_mount_and_no_records_post_anchor(
    tmp_path: Path,
) -> None:
    """Part 3.3: Separate `anchor-writer` with its own key appends anchors to a volume
    `records` mounts read-only (`:ro`); `records` has no `POST /anchor` and only reads anchors.
    """
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    rec_vols = [str(v) for v in (services["records"].get("volumes") or [])]
    assert any("/app/data/anchors:ro" in v for v in rec_vols), (
        f"records must mount /app/data/anchors read-only (:ro), got {rec_vols}"
    )
    assert not any("anchor_writer.ed25519:" in v for v in rec_vols), (
        "records must never mount anchor_writer private key"
    )
    assert "anchor-writer" in services, "docker-compose.yaml must define anchor-writer service"
    aw_vols = [str(v) for v in (services["anchor-writer"].get("volumes") or [])]
    assert any(
        v.endswith(":/app/data/anchors") for v in aw_vols
    ), f"anchor-writer must mount /app/data/anchors writable, got {aw_vols}"
    assert any("anchor_writer.ed25519:" in v and v.endswith(":ro") for v in aw_vols)

    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=anchor_file,
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        from scripts.anchor_writer import write_anchor_once

        svc_keys = load_service_keys()
        assert "anchor_writer" in svc_keys
        r_old = await rec_client.post(
            "/anchor", headers={HEADER_SERVICE_KEY: svc_keys["control_plane"]}
        )
        assert r_old.status_code in {404, 405}, "records must not expose POST /anchor"

        # Anchor writer fetches `/chain-head`, signs with `anchor_writer`, and `records` verifies
        anchor_res = await write_anchor_once(
            records_client=rec_client, anchor_path=anchor_file
        )
        assert anchor_res["anchor_sig"]
        v_resp = await rec_client.get("/verify")
        assert v_resp.status_code == 200
        assert v_resp.json()["anchors_valid"] is True
        assert v_resp.json()["anchors_checked"] == 1

    await rec_store.close()


@pytest.mark.asyncio
async def test_e3_p3_4_partial_card_cancel_handoff_uses_valid_tag_end_to_end(
    tmp_path: Path,
) -> None:
    """Part 3.4: Partial card-cancel failure in `close_account` opens a handoff with a valid tag
    over HTTP end-to-end (`channel -> orchestrator -> close_account -> core -> control_plane`).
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
            backend=InMemoryBackend(CORE_METADATA), records_client=rec_client
        )
        await core_store.initialize(seed=True)
        real_core_app = create_core_app(store=core_store)

        async def _cancel_failing_core_asgi(scope: Any, receive: Any, send: Any) -> None:
            if (
                scope.get("type") == "http"
                and scope.get("method") == "POST"
                and str(scope.get("path") or "").endswith("/cancel")
            ):
                resp = JSONResponse(
                    status_code=500,
                    content={"code": "card_processor_down", "message": "Card processor timeout"},
                )
                await resp(scope, receive, send)
                return
            await real_core_app(scope, receive, send)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_cancel_failing_core_asgi),
            base_url="http://core",
        ) as core_client:
            cp_store = ControlPlaneStore(
                backend=InMemoryBackend(CONTROL_PLANE_METADATA),
                records_client=rec_client,
                core_client=core_client,
            )
            await cp_store.initialize()
            await apply_baseline_to_store(cp_store, internal_cards=[CLOSE_CARD])
            cp_app = create_control_plane_app(store=cp_store)

            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
                ) as cp_client,
                wired_phone_egress(
                    cp_client=cp_client,
                    rec_client=rec_client,
                    core_client=core_client,
                    cp_store=cp_store,
                ) as (egress_client, phone_client),
            ):
                core_store.control_plane_client = cp_client
                ca_app = create_close_account_app(
                    core_client=core_client, records_client=rec_client
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=ca_app), base_url="http://close-account"
                ) as ca_client:
                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        egress_client=egress_client,
                        specialist_clients={"close_account": ca_client},
                        llm=ScriptedLlm(
                            [
                                call_tool_step(
                                    "close_account",
                                    {
                                        "account": "checking ending 1001",
                                        "payout_account": "savings ending 1002",
                                        "reason": "voluntary",
                                    },
                                ),
                                say_step("Prepared."),
                            ]
                        ),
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
                            priya_tok = issue_identity_token("priya", "ops")
                            conv_id = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: john_tok}
                                )
                            ).json()["conversation_id"]

                            r1 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/messages",
                                    headers={HEADER_IDENTITY: john_tok},
                                    json={"message": "Close my checking account"},
                                )
                            ).json()
                            appr_id = r1["approval_card"]["approval_id"]

                            await chan_client.post(
                                f"/conversations/{conv_id}/consent",
                                headers={HEADER_IDENTITY: john_tok},
                                json={"approval_id": appr_id, "decision": "approve"},
                            )
                            otp_code = await read_latest_phone_otp(phone_client)
                            await chan_client.post(
                                f"/conversations/{conv_id}/otp",
                                headers={HEADER_IDENTITY: john_tok},
                                json={"approval_id": appr_id, "code": otp_code},
                            )
                            await cp_client.post(
                                f"/queue/{appr_id}/callback",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={"outcome": "reached", "notes": "Verified John"},
                            )
                            await cp_client.post(
                                f"/queue/{appr_id}/decision",
                                headers={HEADER_IDENTITY: priya_tok},
                                json={"decision": "approve"},
                            )
                            # Resume orchestrator via channel updates
                            upd = await chan_client.get(
                                f"/conversations/{conv_id}/updates",
                                headers={HEADER_IDENTITY: john_tok},
                            )
                            assert upd.status_code == 200
                            upd_body = upd.json()
                            assert upd_body["updates"], f"Expected resumed update in {upd_body}"
                            resumed = upd_body["updates"][-1]["payload"]
                            assert resumed["status"] == "stopped"
                            assert resumed.get("handoff") is not None
                            assert resumed["handoff"]["tag"] == "handoff"

                            q_resp = (
                                await cp_client.get(
                                    "/queue", headers={HEADER_IDENTITY: priya_tok}
                                )
                            ).json()
                            assert any(
                                h["handoff_id"] == resumed["handoff"]["handoff_id"]
                                for h in q_resp["handoffs"]
                            )
                        await chan_store.close()
            await cp_store.close()
        await core_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_e3_p3_5_no_swallowed_errors_no_dead_guards_and_specialists_require_inbound_logging(
    tmp_path: Path,
) -> None:
    """Part 3.5: Errors at `dispatch.py` (facts, handoff, approval verify) and `records/server.py`
    (catalog version provider) are not swallowed; dead `_records_client is None` guards are deleted;
    specialists fail closed when `records` inbound logging is missing or fails.
    """
    for rel in (
        "bank/core/store.py",
        "bank/control_plane/store.py",
        "bank/common/a2a_server.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "self._records_client is None" not in src, f"Dead guard remains in {rel}"

    # Specialist without records_client or FS_RECORDS_URL must fail at startup
    prev_rec_url = None
    import os

    if "FS_RECORDS_URL" in os.environ:
        prev_rec_url = os.environ.pop("FS_RECORDS_URL")
    try:
        with pytest.raises((ValueError, RuntimeError)):
            create_mail_hold_app()
    finally:
        if prev_rec_url is not None:
            os.environ["FS_RECORDS_URL"] = prev_rec_url

    # Specialist fails when `records` `/agent-inbound` returns 500 over HTTP
    broken_rec = FastAPI()

    @broken_rec.post("/agent-inbound")
    async def _fail_inbound() -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "Ledger write failure"})

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as ok_rec_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=broken_rec), base_url="http://broken-records"
        ) as broken_rec_client,
    ):
        core_store = CoreStore(
            backend=InMemoryBackend(CORE_METADATA), records_client=ok_rec_client
        )
        await core_store.initialize(seed=True)
        core_app = create_core_app(store=core_store)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=core_app), base_url="http://core"
        ) as core_client:
            mh_app = create_mail_hold_app(
                core_client=core_client, records_client=broken_rec_client
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mh_app), base_url="http://mail-hold"
            ) as mh_client:
                john_tok = issue_identity_token("CUST001", "customer")
                r_mh = await mh_client.post(
                    "/",
                    headers={"A2A-Version": "1.0"},
                    json={
                        "jsonrpc": "2.0",
                        "id": "1",
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "messageId": "m1",
                                "role": "ROLE_USER",
                                "parts": [
                                    {
                                        "data": ServicingPayload(
                                            mode="prepare",
                                            skill="mail_hold",
                                            values={
                                                "start_date": "2026-06-01",
                                                "end_date": "2026-06-10",
                                            },
                                        ).model_dump(mode="json")
                                    }
                                ],
                            },
                            "metadata": {
                                "fs.identity_token": john_tok,
                                "fs.request_id": "req_mh_err",
                                "fs.conversation_id": "conv_mh_err",
                            },
                        },
                    },
                )
                task_state = (
                    r_mh.json().get("result", {}).get("task", {}).get("status", {}).get("state")
                )
                assert task_state == "TASK_STATE_FAILED", (
                    f"Specialist swallowed inbound log error (state={task_state})"
                )
        await core_store.close()
    await rec_store.close()


@pytest.mark.asyncio
async def test_e3_p3_6_dispatcher_a2a_llm_clients_closed_and_no_eager_module_app_globals(
    tmp_path: Path,
) -> None:
    """Part 3.6: Lifespan closes `SpecialistDispatcher.a2a_client` and LLM HTTP clients;
    no server module instantiates an eager `app = create_*_app()` global at import time.
    """
    for rel in (
        "bank/control_plane/server.py",
        "bank/records/server.py",
        "bank/core/server.py",
        "bank/egress/server.py",
        "bank/channel/server.py",
    ):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "app":
                        pytest.fail(f"Eager module-level `app = ...` global in {rel}")

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_app = create_records_app(store=rec_store, control_plane_client=make_sync_cp_client())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=rec_client
        )
        await cp_store.initialize()
        cp_app = create_control_plane_app(store=cp_store)
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
            ) as cp_client,
            wired_model_gateway(rec_client=rec_client, cp_client=cp_client) as gw_client,
        ):
            orch_app = create_orchestrator_app(
                control_plane_client=cp_client,
                records_client=rec_client,
                gateway_http_client=gw_client,
            )
            ac_app = create_address_change_app(
                records_client=rec_client,
                gateway_http_client=gw_client,
            )
            async with orch_app.router.lifespan_context(orch_app):
                assert not orch_app.state.dispatcher.a2a_client._pool.is_closed
                assert not orch_app.state.executor.agent.model._fs_http_client.is_closed
            assert orch_app.state.dispatcher.a2a_client._pool.is_closed
            assert orch_app.state.executor.agent.model._fs_http_client.is_closed

            async with ac_app.router.lifespan_context(ac_app):
                pass
            for c in ac_app.state.clients:
                if hasattr(c, "_llm"):
                    assert c._llm._fs_http_client.is_closed
        await cp_store.close()
    await rec_store.close()


def test_e3_p3_7_falsifiable_rollback_p10_and_subprocess_tests() -> None:
    """Part 3.7: Rollback test uses real `customer_id` PK, `P10` uses an async barrier instead of
    wall-clock/source grep, and `test_pass_e2_part2.py` avoids `stdout=PIPE` and port races.
    """
    e2_p1_src = (REPO_ROOT / "tests" / "regression" / "test_pass_e2_part1.py").read_text(
        encoding="utf-8"
    )
    assert '"id": "CUST_DIRTY"' not in e2_p1_src
    assert '"customer_id": "CUST_DIRTY"' in e2_p1_src

    defects_src = (REPO_ROOT / "tests" / "regression" / "test_review_defects.py").read_text(
        encoding="utf-8"
    )
    p10_slice = defects_src.split("def test_p10_")[1].split("def test_c1_")[0]
    assert "perf_counter" not in p10_slice
    assert "rglob" not in p10_slice

    e2_p2_src = (REPO_ROOT / "tests" / "regression" / "test_pass_e2_part2.py").read_text(
        encoding="utf-8"
    )
    assert "stdout=subprocess.PIPE" not in e2_p2_src
    assert "proc.kill()" in e2_p2_src


def test_e3_p3_8_no_fail_in_hooks_in_production_and_catalog_driven_auditor() -> None:
    """Part 3.8: `fail_in_*` test hooks are deleted from `open_account` and `close_account`,
    and `auditor.py` routes vendor outbound/inbound checks by catalog `kind == 'vendor'`.
    """
    for fn in (
        build_open_account_graph,
        create_open_account_app,
        build_close_account_workflow,
        create_close_account_app,
    ):
        params = set(inspect.signature(fn).parameters.keys())
        assert not any(p.startswith("fail_in_") for p in params), (
            f"Test hook parameter left on {fn.__name__}: {params}"
        )

    # Behavioral check: a catalog vendor other than `card_services` (`wire_vendor`) has no
    # `agent_inbound` row (because external vendors don't write to internal bank `records`)
    # and must pass `logs_agree` when reconciled in `outside_calls`!
    bundle = {
        "events": [
            {
                "seq": 1,
                "at": "2026-11-10T01:00:00Z",
                "request_id": "req_wv_1",
                "conversation_id": "conv_wv_1",
                "trace_id": "",
                "type": "request_started",
                "actor": {"kind": "customer", "id": "cust_h1"},
                "data": {"channel": "web_form", "skill": "wire_status"},
                "versions": {"policy_hash": "p1"},
                "prev_hash": "0" * 64,
                "hash": "a" * 64,
                "sig": "s",
            }
        ],
        "model_calls": [],
        "outside_calls": [
            {
                "id": 1,
                "at": "2026-11-10T01:00:01Z",
                "request_id": "req_wv_1",
                "conversation_id": "conv_wv_1",
                "trace_id": "",
                "source_agent": "orchestrator",
                "destination": "vendor:wire_vendor",
                "vendor_call_id": "vcall_wv_1",
                "field_names": ["wire_ref"],
                "status_code": 200,
                "row_hash": "r",
                "sig": "s",
            }
        ],
        "agent_outbound": [
            {
                "id": 1,
                "at": "2026-11-10T01:00:01Z",
                "request_id": "req_wv_1",
                "conversation_id": "conv_wv_1",
                "trace_id": "",
                "agent": "wire_vendor",
                "task_id": "t1",
                "mode": "prepare",
                "skill": "wire_status",
                "status": "completed",
                "row_hash": "r",
                "sig": "s",
            }
        ],
        "agent_inbound": [],
        "notices": [],
    }
    report = evaluate_audit_bundle(
        bundle,
        catalog_entries=[
            {
                "name": "wire_vendor",
                "kind": "vendor",
                "status": "approved",
                "approved_scopes": {"wire_status": ["wire_ref"]},
            }
        ],
        core_receipts=[],
        vendor_reconciliation={"calls": [{"vendor_call_id": "vcall_wv_1"}]},
    )
    assert report["logs_agree"] is True, (
        f"Catalog-driven vendor `wire_vendor` failed logs_agree: {report['violations']}"
    )
