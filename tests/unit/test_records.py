"""Unit tests for `bank.records`: hash chain, Ed25519 signatures, anchors, roles (§3.1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.routing import APIRoute

from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY, HEADER_SERVICE_KEY
from bank.common.keys import load_service_keys
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore


def _svc_headers(service_name: str = "orchestrator") -> dict[str, str]:
    return {HEADER_SERVICE_KEY: load_service_keys()[service_name]}


@pytest.fixture(params=["memory", "sqlite"])
async def records_env(request: pytest.FixtureRequest, tmp_path: Path):
    anchor_file = tmp_path / "anchors" / "anchors.log"
    backend: StorageBackend
    if request.param == "memory":
        backend = InMemoryBackend(RECORDS_METADATA)
    else:
        db_file = tmp_path / "records.db"
        backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{db_file}")

    store = RecordsStore(backend=backend, anchor_path=anchor_file)
    await store.initialize()
    app = create_records_app(store=store, anchor_path=anchor_file)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://records") as client:
        yield {"store": store, "client": client, "app": app, "anchor_file": anchor_file}
    await store.close()


def test_records_has_zero_update_or_delete_routes() -> None:
    """Build Plan §3.1: A route-table test proves there are no update or delete endpoints."""
    app = create_records_app()
    forbidden_methods = {"PUT", "PATCH", "DELETE"}
    for route in app.routes:
        if isinstance(route, APIRoute):
            overlap = forbidden_methods.intersection(route.methods or set())
            assert not overlap, f"Forbidden mutating HTTP method {overlap} on route {route.path}"


@pytest.mark.asyncio
async def test_records_chain_verify_and_tamper_detection(records_env: dict) -> None:
    client: httpx.AsyncClient = records_env["client"]
    store: RecordsStore = records_env["store"]
    cust_tok = issue_identity_token("CUST001", "customer")

    r1 = await client.post(
        "/events",
        headers={**_svc_headers("orchestrator"), HEADER_IDENTITY: cust_tok},
        json={
            "request_id": "req_101",
            "conversation_id": "conv_101",
            "type": "request_started",
            "actor": {"kind": "customer", "id": "CUST001"},
            "data": {"channel": "web"},
        },
    )
    assert r1.status_code == 200
    ev1 = r1.json()
    assert ev1["seq"] == 1
    assert ev1["prev_hash"] == "0" * 64

    r2 = await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_101",
            "conversation_id": "conv_101",
            "type": "plan_made",
            "actor": {"kind": "service", "id": "orchestrator"},
            "data": {"actions": ["address_change", "mail_hold", "close_account"]},
        },
    )
    assert r2.status_code == 200
    ev2 = r2.json()
    assert ev2["seq"] == 2
    assert ev2["prev_hash"] == ev1["hash"]

    verify_ok = (await client.get("/verify")).json()
    assert verify_ok["valid"] is True
    assert verify_ok["event_count"] == 2

    # Write anchor via dedicated anchor writer
    from scripts.anchor_writer import write_anchor_once

    anchor_entry = await write_anchor_once(
        records_client=client, anchor_path=records_env["anchor_file"]
    )
    assert anchor_entry["seq"] == 2

    verify_with_anchor = (await client.get("/verify")).json()
    assert verify_with_anchor["valid"] is True
    assert verify_with_anchor["anchors_checked"] == 1

    # Tamper with row 1 data in the underlying storage backend -> verify must fail
    await store.backend.update_rows(
        "events",
        where={"seq": 1},
        values={"data": {"channel": "tampered"}},
    )
    verify_tampered = (await client.get("/verify")).json()
    assert verify_tampered["valid"] is False
    assert any("hash mismatch" in err for err in verify_tampered["errors"])


@pytest.mark.asyncio
async def test_records_rewritten_chain_fails_against_anchor(records_env: dict) -> None:
    from scripts.anchor_writer import write_anchor_once

    client: httpx.AsyncClient = records_env["client"]
    store: RecordsStore = records_env["store"]

    await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_201",
            "type": "request_started",
            "data": {"step": 1},
        },
    )
    await write_anchor_once(records_client=client, anchor_path=records_env["anchor_file"])

    # Simulate an attacker deleting all rows in DB to rewrite the chain from scratch
    await store.backend.delete_rows("events", where={"seq": 1})
    await store.backend.delete_rows("events", where={"seq": 2})

    verify_after_wipe = (await client.get("/verify")).json()
    assert verify_after_wipe["valid"] is False
    assert verify_after_wipe["anchors_valid"] is False
    assert any("missing from events table" in err for err in verify_after_wipe["anchor_errors"])


@pytest.mark.asyncio
async def test_records_rejects_free_text_and_enforces_role_visibility(records_env: dict) -> None:
    client: httpx.AsyncClient = records_env["client"]

    # Customer free text in event.data must be rejected
    bad_ev = await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_301",
            "type": "request_started",
            "data": {"free_text": "My secret message"},
        },
    )
    assert bad_ev.status_code == 400

    # Log a request_started event, an approval_requested event, and a model call with prompts
    await client.post(
        "/events",
        headers=_svc_headers("orchestrator"),
        json={
            "request_id": "req_301",
            "type": "request_started",
            "data": {"channel": "web"},
        },
    )
    await client.post(
        "/events",
        headers=_svc_headers("control_plane"),
        json={
            "request_id": "req_301",
            "type": "approval_requested",
            "data": {"approval_id": "appr_1"},
        },
    )
    await client.post(
        "/model-calls",
        headers=_svc_headers("model_gateway"),
        json={
            "request_id": "req_301",
            "conversation_id": "conv_301",
            "agent": "orchestrator",
            "model_alias": "fs-default",
            "model_upstream": "scripted",
            "prompt_messages": [{"role": "user", "content": "Close checking ending 1001"}],
            "response_text": "Calling close_account",
            "tool_calls": ["close_account"],
            "status": "success",
        },
    )

    risk_token = issue_identity_token("dana", "risk")
    ops_token = issue_identity_token("priya", "ops")
    cust_token = issue_identity_token("CUST001", "customer")

    # Risk sees all events and full prompts
    risk_tl = (await client.get("/requests/req_301", headers={HEADER_IDENTITY: risk_token})).json()
    assert len(risk_tl["events"]) == 2
    assert risk_tl["model_calls"][0]["prompt_messages"] is not None

    # Ops sees only queue-related events and has prompts redacted
    ops_tl = (await client.get("/requests/req_301", headers={HEADER_IDENTITY: ops_token})).json()
    assert [e["type"] for e in ops_tl["events"]] == ["approval_requested"]
    assert ops_tl["model_calls"][0]["prompt_messages"] is None
    assert ops_tl["model_calls"][0]["response_text"] is None

    # Customer cannot read staff audit timelines
    cust_resp = await client.get("/requests/req_301", headers={HEADER_IDENTITY: cust_token})
    assert cust_resp.status_code == 403


@pytest.mark.asyncio
async def test_records_retention_purge_redacts_old_prompts(records_env: dict) -> None:
    client: httpx.AsyncClient = records_env["client"]
    store: RecordsStore = records_env["store"]
    old_date = (datetime.now(UTC) - timedelta(days=95)).isoformat().replace("+00:00", "Z")

    await client.post(
        "/model-calls",
        headers=_svc_headers("model_gateway"),
        json={
            "request_id": "req_old",
            "conversation_id": "conv_old",
            "agent": "orchestrator",
            "prompt_messages": [{"role": "user", "content": "old prompt"}],
            "response_text": "old reply",
            "tool_calls": [],
        },
    )
    # Age req_old past the fixed 90-day retention horizon
    await store.backend.update_rows(
        "model_calls",
        where={"request_id": "req_old"},
        values={"at": old_date},
    )
    await client.post(
        "/model-calls",
        headers=_svc_headers("model_gateway"),
        json={
            "request_id": "req_new",
            "conversation_id": "conv_new",
            "agent": "orchestrator",
            "prompt_messages": [{"role": "user", "content": "recent prompt"}],
            "response_text": "recent reply",
            "tool_calls": [],
        },
    )

    purge_resp = await client.post("/retention/purge", headers=_svc_headers("control_plane"))
    assert purge_resp.status_code == 200
    assert purge_resp.json()["purged_model_calls"] == 1

    auditor_token = issue_identity_token("auditor", "auditor")
    old_tl = (
        await client.get("/requests/req_old", headers={HEADER_IDENTITY: auditor_token})
    ).json()
    assert old_tl["model_calls"][0]["prompt_messages"] is None
    assert old_tl["model_calls"][0]["purged"] is True

    new_tl = (
        await client.get("/requests/req_new", headers={HEADER_IDENTITY: auditor_token})
    ).json()
    assert new_tl["model_calls"][0]["prompt_messages"] is not None
    assert new_tl["model_calls"][0]["purged"] is False
