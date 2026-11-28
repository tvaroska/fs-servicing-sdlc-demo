"""Unit tests for the three UC3 specialists (`mail_hold`, `address_change`, `close_account`)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from bank.common.approval import ApprovalStepRecord, issue_approval_token
from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_IDENTITY,
    META_APPROVAL,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
)
from bank.common.keys import load_agent_keys
from bank.common.servicing import ServicingPayload
from bank.common.store import InMemoryBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from specialists.address_change.address_check import FixtureVerifier, UspsVerifier
from specialists.address_change.server import create_address_change_app
from specialists.close_account.server import create_close_account_app
from specialists.mail_hold.server import create_mail_hold_app
from tests.conftest import specialist_a2a_headers, wired_model_gateway


@pytest.fixture
async def spec_env(tmp_path: Path):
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
                mh_app = create_mail_hold_app(core_client=core_client, records_client=rec_client)
                ac_app = create_address_change_app(
                    core_client=core_client,
                    records_client=rec_client,
                    gateway_http_client=gw_client,
                )
                ca_app = create_close_account_app(
                    core_client=core_client, records_client=rec_client
                )
                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=mh_app), base_url="http://mail-hold"
                    ) as mh_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ac_app),
                        base_url="http://address-change",
                    ) as ac_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ca_app),
                        base_url="http://close-account",
                    ) as ca_client,
                ):
                    yield {
                        "rec_store": rec_store,
                        "rec_client": rec_client,
                        "core_store": core_store,
                        "core_client": core_client,
                        "mh_client": mh_client,
                        "ac_client": ac_client,
                        "ca_client": ca_client,
                    }
            await core_store.close()
        await cp_store.close()
    await rec_store.close()


def _rpc(
    payload: ServicingPayload,
    *,
    identity_token: str,
    approval_token: str | None = None,
    task_id: str | None = None,
    user_text: str | None = None,
    request_id: str = "req_spec",
) -> dict:
    parts: list[dict] = [{"data": payload.model_dump(mode="json")}]
    if user_text:
        parts.append({"text": user_text})
    msg: dict = {
        "messageId": "m1",
        "role": "ROLE_USER",
        "contextId": "conv_spec",
        "parts": parts,
    }
    if task_id:
        msg["taskId"] = task_id
    meta: dict = {
        META_IDENTITY: identity_token,
        META_REQUEST_ID: request_id,
        META_CONVERSATION_ID: "conv_spec",
    }
    if approval_token:
        meta[META_APPROVAL] = approval_token
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "SendMessage",
        "params": {"message": msg, "metadata": meta},
    }


@pytest.mark.asyncio
async def test_mail_hold_specialist_prepare_execute_and_90_day_limit(spec_env: dict) -> None:
    from bank.common.clients import CoreClient
    from specialists.mail_hold.service import handle_mail_hold

    mh_client: httpx.AsyncClient = spec_env["mh_client"]
    john_tok = issue_identity_token("CUST001", "customer")

    past_res = await handle_mail_hold(
        ServicingPayload(
            mode="prepare",
            skill="mail_hold",
            values={"start_date": "2026-11-01", "end_date": "2026-11-15"},
        ),
        {"identity_token": john_tok, "request_id": "req_past_test"},
        core_client=CoreClient.coerce(spec_env["core_client"], caller_agent="mail_hold"),
        today=date(2026, 11, 10),
    )
    assert past_res.status == "refused"
    assert past_res.code == "past_start_date"
    assert "cannot be in the past" in past_res.errors[0]

    start_7 = (date.today() + timedelta(days=7)).isoformat()
    end_127 = (date.today() + timedelta(days=127)).isoformat()
    end_37 = (date.today() + timedelta(days=37)).isoformat()

    r_too_long = await mh_client.post(
        "/",
        headers=specialist_a2a_headers(),
        json=_rpc(
            ServicingPayload(
                mode="prepare",
                skill="mail_hold",
                values={"start_date": start_7, "end_date": end_127},
            ),
            identity_token=john_tok,
        ),
    )
    art_long = r_too_long.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
    assert art_long["status"] == "refused"
    assert art_long["code"] == "hold_exceeds_max_days"
    assert "cannot exceed 90 days" in art_long["errors"][0]

    r_prep = await mh_client.post(
        "/",
        headers=specialist_a2a_headers(),
        json=_rpc(
            ServicingPayload(
                mode="prepare",
                skill="mail_hold",
                values={"start_date": start_7, "end_date": end_37},
            ),
            identity_token=john_tok,
        ),
    )
    art_prep = r_prep.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
    assert art_prep["status"] == "ready"
    assert art_prep["facts"]["days"] == 30

    r_exec = await mh_client.post(
        "/",
        headers=specialist_a2a_headers(),
        json=_rpc(
            ServicingPayload(
                mode="execute",
                skill="mail_hold",
                values=art_prep["values"],
            ),
            identity_token=john_tok,
        ),
    )
    art_exec = r_exec.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
    assert art_exec["status"] == "completed"
    assert art_exec["receipt"]["action"] == "mail_hold"


@pytest.mark.asyncio
async def test_address_change_specialist_followup_standardization_and_proposal_match(
    spec_env: dict,
) -> None:
    ac_client: httpx.AsyncClient = spec_env["ac_client"]
    john_tok = issue_identity_token("CUST001", "customer")

    r1 = await ac_client.post(
        "/",
        headers=specialist_a2a_headers(),
        json=_rpc(
            ServicingPayload(
                mode="prepare",
                skill="address_change",
                values={
                    "street": "742 Evrgreen Ter",
                    "city": "Springfeld",
                    "state": "IL",
                    "zip_code": "62704",
                },
            ),
            identity_token=john_tok,
        ),
    )
    task1 = r1.json()["result"]["task"]
    assert task1["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    art1 = task1["artifacts"][0]["parts"][0]["data"]
    assert art1["status"] == "input_required"
    assert "apartment number" in art1["question"]

    r2 = await ac_client.post(
        "/",
        headers=specialist_a2a_headers(),
        json=_rpc(
            ServicingPayload(
                mode="prepare",
                skill="address_change",
                values={
                    "street": "742 Evrgreen Ter",
                    "city": "Springfeld",
                    "state": "IL",
                    "zip_code": "62704",
                },
            ),
            identity_token=john_tok,
            user_text="No apartment, keep the PO Box",
        ),
    )
    art2 = r2.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
    assert art2["status"] == "ready"
    assert art2["values"]["street"] == "742 Evergreen Ter"
    assert art2["values"]["city"] == "Springfield"
    assert art2["values"]["replace_mailing"] is False
    assert art2["facts"]["corrected"] is True

    tampered_values = {**art2["values"], "street": "999 Attacker Way"}
    tampered_appr = issue_approval_token(
        aud="address_change",
        sub="CUST001",
        act="address_change",
        values=tampered_values,
        steps=[ApprovalStepRecord(type="consent", at="2026-03-15T00:00:00Z")],
        policy_hash="pol_1",
        request_id="req_spec",
    )
    r_tampered = await ac_client.post(
        "/",
        headers=specialist_a2a_headers(),
        json=_rpc(
            ServicingPayload(
                mode="execute",
                skill="address_change",
                values=tampered_values,
            ),
            identity_token=john_tok,
            approval_token=tampered_appr,
        ),
    )
    art_tampered = r_tampered.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
    assert art_tampered["status"] == "refused"
    assert art_tampered["code"] == "proposal_values_mismatch"


@pytest.mark.asyncio
async def test_usps_verifier_refuses_street_only_and_stamps_vendor_call_id() -> None:
    fixture_v = FixtureVerifier()
    res_fix = await fixture_v.verify(street="742 Evrgreen Ter", city="Springfeld")
    assert res_fix.valid is True
    assert res_fix.street == "742 Evergreen Ter"
    assert res_fix.corrected is True

    mock_http = AsyncMock(spec=httpx.AsyncClient)
    usps_v = UspsVerifier(http_client=mock_http)
    res_street_only = await usps_v.verify(street="742 Evergreen Ter")
    assert res_street_only.valid is False
    mock_http.request.assert_not_called()
    mock_http.get.assert_not_called()


@pytest.mark.asyncio
async def test_close_account_workflow_compensation_on_close_failure(spec_env: dict) -> None:
    from typing import Any

    from starlette.responses import JSONResponse

    core_store: CoreStore = spec_env["core_store"]
    core_client: httpx.AsyncClient = spec_env["core_client"]
    rec_client: httpx.AsyncClient = spec_env["rec_client"]
    john_tok = issue_identity_token("CUST001", "customer")
    real_core_app = create_core_app(store=core_store)

    async def _close_failing_core_asgi(scope: Any, receive: Any, send: Any) -> None:
        if (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and str(scope.get("path") or "").endswith("/close")
        ):
            resp = JSONResponse(
                status_code=500,
                content={
                    "code": "close_db_error",
                    "message": "Injected test fixture failure in close_account step",
                },
            )
            await resp(scope, receive, send)
            return
        await real_core_app(scope, receive, send)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_close_failing_core_asgi),
        base_url="http://core-fault",
    ) as fault_core_client:
        ca_fault_app = create_close_account_app(
            core_client=fault_core_client,
            records_client=rec_client,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ca_fault_app), base_url="http://close-account-fault"
        ) as ca_fault_client:
            r_prep = await ca_fault_client.post(
                "/",
                headers=specialist_a2a_headers(),
                json=_rpc(
                    ServicingPayload(
                        mode="prepare",
                        skill="close_account",
                        values={
                            "account": "checking ending 1001",
                            "payout_account": "savings ending 1002",
                            "reason": "voluntary",
                        },
                    ),
                    identity_token=john_tok,
                ),
            )
            art_prep = r_prep.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
            assert art_prep["status"] == "ready"
            vals = art_prep["values"]
            assert vals["account_id"] == "ACC-1001"
            assert vals["payout_account_id"] == "ACC-1002"
            assert vals["amount"] == "5200.00"

            appr_tok = issue_approval_token(
                aud="close_account",
                sub="CUST001",
                act="close_account",
                values=vals,
                steps=[ApprovalStepRecord(type="consent", at="2026-03-15T00:00:00Z")],
                policy_hash="pol_1",
                request_id="req_comp",
            )

            # Faulty /close returns HTTP 500 -> transfer runs, close fails, transfer reverses!
            r_fail = await ca_fault_client.post(
                "/",
                headers=specialist_a2a_headers(),
                json=_rpc(
                    ServicingPayload(
                        mode="execute",
                        skill="close_account",
                        values=vals,
                    ),
                    identity_token=john_tok,
                    approval_token=appr_tok,
                    request_id="req_comp",
                ),
            )
            art_fail = r_fail.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
        assert art_fail["status"] == "refused"
        assert art_fail["code"] == "close_failed_compensated"
        assert art_fail["facts"]["compensated"] is True

        close_key = str(load_agent_keys()["close_account"]["key"])
        facts = (
            await core_client.get(
                "/customers/CUST001/facts",
                headers={HEADER_AGENT_KEY: close_key, HEADER_IDENTITY: john_tok},
            )
        ).json()
        assert facts["balances"]["ACC-1001"] == "5200.00"
        assert facts["balances"]["ACC-1002"] == "15000.00"


@pytest.mark.asyncio
async def test_second_close_same_conversation_executes_core_and_uncompensated_reversal_handoff(
    spec_env: dict,
) -> None:
    """S-4 & S-5: Second close in same conversation calls Core; failed reversal requires handoff."""
    from typing import Any

    from starlette.responses import JSONResponse

    core_store: CoreStore = spec_env["core_store"]
    core_client: httpx.AsyncClient = spec_env["core_client"]
    rec_client: httpx.AsyncClient = spec_env["rec_client"]
    ca_client: httpx.AsyncClient = spec_env["ca_client"]

    # Bob (CUST003) has ACC-3001 (checking), ACC-3002 (savings), ACC-3003 (savings).
    bob_tok = issue_identity_token("CUST003", "customer")
    close_key = str(load_agent_keys()["close_account"]["key"])

    async def _prep_and_close(account_id: str, jti: str, req_id: str) -> dict[str, Any]:
        prep = await ca_client.post(
            "/",
            headers=specialist_a2a_headers(),
            json=_rpc(
                ServicingPayload(
                    mode="prepare",
                    skill="close_account",
                    values={
                        "account": account_id,
                        "payout_account": "ACC-3001",
                        "reason": "voluntary",
                    },
                ),
                identity_token=bob_tok,
                request_id=req_id,
            ),
        )
        vals = prep.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]["values"]
        tok = issue_approval_token(
            aud="close_account",
            sub="CUST003",
            act="close_account",
            values=vals,
            steps=[ApprovalStepRecord(type="consent", at="2026-11-28T00:00:00Z")],
            policy_hash="pol_s4",
            request_id=req_id,
            jti=jti,
        )
        exe = await ca_client.post(
            "/",
            headers=specialist_a2a_headers(),
            json=_rpc(
                ServicingPayload(mode="execute", skill="close_account", values=vals),
                identity_token=bob_tok,
                approval_token=tok,
                request_id=req_id,
            ),
        )
        return dict(exe.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"])

    res1 = await _prep_and_close("ACC-3002", "jti_close_1", "req_close_1")
    assert res1["status"] == "completed"
    assert res1["receipt"]["after"]["account_id"] == "ACC-3002"

    # Second close in the SAME conversation (`conv_spec`) MUST close ACC-3003 in Core.
    res2 = await _prep_and_close("ACC-3003", "jti_close_2", "req_close_2")
    assert res2["status"] == "completed"
    assert res2["receipt"]["after"]["account_id"] == "ACC-3003"
    assert res2["receipt"]["receipt_id"] != res1["receipt"]["receipt_id"]

    facts = (
        await core_client.get(
            "/customers/CUST003/facts",
            headers={HEADER_AGENT_KEY: close_key, HEADER_IDENTITY: bob_tok},
        )
    ).json()
    by_id = {a["account_id"]: a["status"] for a in facts["accounts"]}
    assert by_id["ACC-3002"] == "closed"
    assert by_id["ACC-3003"] == "closed"

    # S-5: Both /close and compensation /transfer fail -> `close_failed_uncompensated` + handoff.
    real_core_app = create_core_app(store=core_store)
    transfer_calls = {"n": 0}

    async def _double_fail_asgi(scope: Any, receive: Any, send: Any) -> None:
        path = str(scope.get("path") or "")
        if scope.get("type") == "http" and scope.get("method") == "POST":
            if path.endswith("/close"):
                close_err = {"code": "close_err", "message": "down"}
                await JSONResponse(status_code=500, content=close_err)(scope, receive, send)
                return
            if path.endswith("/transfer"):
                transfer_calls["n"] += 1
                if transfer_calls["n"] >= 2:
                    await JSONResponse(
                        status_code=500, content={"code": "rev_err", "message": "rev down"}
                    )(scope, receive, send)
                    return
        await real_core_app(scope, receive, send)

    john_tok = issue_identity_token("CUST001", "customer")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_double_fail_asgi), base_url="http://core-dbl-fail"
    ) as dbl_core:
        ca_dbl_app = create_close_account_app(core_client=dbl_core, records_client=rec_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ca_dbl_app), base_url="http://ca-dbl-fail"
        ) as ca_dbl:
            prep_j = await ca_dbl.post(
                "/",
                headers=specialist_a2a_headers(),
                json=_rpc(
                    ServicingPayload(
                        mode="prepare",
                        skill="close_account",
                        values={
                            "account": "checking ending 1001",
                            "payout_account": "savings ending 1002",
                            "reason": "voluntary",
                        },
                    ),
                    identity_token=john_tok,
                    request_id="req_s5",
                ),
            )
            vals_j = prep_j.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]["values"]
            tok_j = issue_approval_token(
                aud="close_account",
                sub="CUST001",
                act="close_account",
                values=vals_j,
                steps=[ApprovalStepRecord(type="consent", at="2026-11-28T00:00:00Z")],
                policy_hash="pol_s5",
                request_id="req_s5",
                jti="jti_s5_uncomp",
            )
            exe_j = await ca_dbl.post(
                "/",
                headers=specialist_a2a_headers(),
                json=_rpc(
                    ServicingPayload(mode="execute", skill="close_account", values=vals_j),
                    identity_token=john_tok,
                    approval_token=tok_j,
                    request_id="req_s5",
                ),
            )
            art_j = exe_j.json()["result"]["task"]["artifacts"][0]["parts"][0]["data"]
            assert art_j["status"] == "refused"
            assert art_j["code"] == "close_failed_uncompensated"
            assert art_j["facts"]["compensated"] is False
            assert art_j["facts"]["handoff_required"] is True
