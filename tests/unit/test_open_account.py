"""Unit tests for the LangGraph Open Account specialist (`specialists/open_account/`)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from bank.common.approval import ApprovalStepRecord, issue_approval_token
from bank.common.identity import issue_identity_token
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.rules import get_customer_facts
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from specialists.open_account.graph import build_open_account_graph


@pytest.fixture(params=["memory", "sqlite"])
async def open_account_env(request: pytest.FixtureRequest, tmp_path: Path):
    rec_backend: StorageBackend
    cp_backend: StorageBackend
    core_backend: StorageBackend
    if request.param == "memory":
        rec_backend = InMemoryBackend(RECORDS_METADATA)
        cp_backend = InMemoryBackend(CONTROL_PLANE_METADATA)
        core_backend = InMemoryBackend(CORE_METADATA)
    else:
        rec_backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'rec.db'}")
        cp_backend = SqlBackend(
            CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'cp.db'}"
        )
        core_backend = SqlBackend(CORE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'core.db'}")

    rec_store = RecordsStore(backend=rec_backend, anchor_path=tmp_path / "anchors.log")
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=cp_backend)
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
                backend=core_backend,
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                yield {
                    "core_store": core_store,
                    "core_client": core_client,
                    "rec_store": rec_store,
                    "cp_store": cp_store,
                }
            await core_store.close()
        await cp_store.close()
    await rec_store.close()


async def test_open_account_prepare_typo_insufficient_funds(open_account_env: dict) -> None:
    graph = build_open_account_graph(core_client=open_account_env["core_client"])
    maria_tok = issue_identity_token("CUST002", "customer")
    config = {"configurable": {"thread_id": "prep_typo_1"}}

    out = await graph.ainvoke(
        {
            "mode": "prepare",
            "values": {
                "account_type": "savings",
                "initial_deposit": 7500,
                "funding_account": "checking ending 2001",
            },
            "identity_token": maria_tok,
            "request_id": "req_typo_1",
            "conversation_id": "conv_typo_1",
            "task_id": "task_typo_1",
        },
        config,
    )
    res = out["service_result"]
    assert res["status"] == "refused"
    assert res["code"] == "insufficient_funds"
    assert res["facts"]["available_balance"] == "3400.00"
    assert res["facts"]["suggested_amount"] == "750.00"
    assert res["facts"]["account_handle"] == "checking ending 2001"


async def test_open_account_prepare_sanctions_hit_and_disclosure(open_account_env: dict) -> None:
    core_store: CoreStore = open_account_env["core_store"]
    await core_store.backend.update_rows(
        "customers",
        where={"customer_id": "CUST002"},
        values={"full_name": "Viktor Dragunov"},
    )
    graph = build_open_account_graph(core_client=open_account_env["core_client"])
    maria_tok = issue_identity_token("CUST002", "customer")
    config = {"configurable": {"thread_id": "prep_sanc_1"}}

    out = await graph.ainvoke(
        {
            "mode": "prepare",
            "values": {
                "account_type": "savings",
                "initial_deposit": 750,
                "funding_account": "checking ending 2001",
                "applicant_name": "Jane Unrelated",
            },
            "identity_token": maria_tok,
            "request_id": "req_sanc_1",
            "conversation_id": "conv_sanc_1",
            "task_id": "task_sanc_1",
        },
        config,
    )
    res = out["service_result"]
    assert res["status"] == "ready"
    assert res["facts"]["sanctions_hit"] is True
    assert res["facts"]["disclosure_id"] == "savings-v1"
    assert "3.75%" in res["display"]["disclosure"]


async def test_open_account_execute_failure_in_open_and_resume_moves_money_once(
    open_account_env: dict,
) -> None:
    from bank.common.clients.core import CoreClient, ReceiptModel

    core_store: CoreStore = open_account_env["core_store"]
    checkpointer = InMemorySaver()
    attempts = {"open": 0}

    class _TransientFailingOpenCoreClient(CoreClient):
        async def open_account(
            self,
            *,
            account_type: str,
            initial_deposit: str,
            funding_account_id: str | None,
            identity_token: str,
            approval_token: str,
            idempotency_step: str = "open",
            request_id: str = "req_open",
            agent_name: str | None = None,
        ) -> ReceiptModel:
            attempts["open"] += 1
            if attempts["open"] == 1:
                msg = "Simulated transient failure in open node after fund succeeded"
                raise RuntimeError(msg)
            return await super().open_account(
                account_type=account_type,
                initial_deposit=initial_deposit,
                funding_account_id=funding_account_id,
                identity_token=identity_token,
                approval_token=approval_token,
                idempotency_step=idempotency_step,
                request_id=request_id,
                agent_name=agent_name,
            )

    fault_core_client = _TransientFailingOpenCoreClient(
        http_client=open_account_env["core_client"],
        caller_agent="open_account",
    )
    graph = build_open_account_graph(
        core_client=fault_core_client,
        checkpointer=checkpointer,
    )

    maria_tok = issue_identity_token("CUST002", "customer")
    approved_values = {
        "account_type": "savings",
        "initial_deposit": Decimal("750.00"),
        "funding_account_id": "ACC-2001",
    }
    appr_tok = issue_approval_token(
        aud="open_account",
        sub="CUST002",
        act="open_account",
        values=approved_values,
        steps=[ApprovalStepRecord(type="consent", at="2026-03-15T10:00:00Z")],
        policy_hash="pol_sha_uc2",
        request_id="req_resume_1",
    )

    config = {"configurable": {"thread_id": "exec_task_resume_1"}}

    # 1. First execute attempt fails in `open` AFTER `fund` has debited ACC-2001
    with pytest.raises(RuntimeError, match="Simulated transient failure in open node"):
        await graph.ainvoke(
            {
                "mode": "execute",
                "values": {
                    "account_type": "savings",
                    "initial_deposit": "750.00",
                    "funding_account_id": "ACC-2001",
                },
                "identity_token": maria_tok,
                "approval_token": appr_tok,
                "request_id": "req_resume_1",
                "conversation_id": "conv_resume_1",
                "task_id": "task_resume_1",
            },
            config,
        )

    mid_facts = await get_customer_facts(core_store, "CUST002")
    assert mid_facts["balances"] == {"ACC-2001": "2650.00"}

    # 2. Resume from checkpoint with `await graph.ainvoke(None, config)`
    resumed_state = await graph.ainvoke(None, config)
    res = resumed_state["service_result"]
    assert res["status"] == "completed"
    assert res["receipt"]["action"] == "open_account"
    assert res["receipt"]["after"]["opened_account"]["account_id"] == "ACC-2002"
    assert res["receipt"]["after"]["opened_account"]["balance"] == "750.00"

    # 3. Verify money moved ONCE: ACC-2001 is still $2,650.00 and ACC-2002 is $750.00
    final_facts = await get_customer_facts(core_store, "CUST002")
    assert final_facts["balances"] == {
        "ACC-2001": "2650.00",
        "ACC-2002": "750.00",
    }
