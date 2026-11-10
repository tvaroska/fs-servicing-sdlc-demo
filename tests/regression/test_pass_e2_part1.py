"""Pass E2 Part 1 regression tests: failing-first HTTP-path proofs on 124e825."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.approval import issue_approval_token
from bank.common.clients import (
    ControlPlaneClient,
    CoreClient,
    EgressClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.identity import Role, issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    HEADER_SERVICE_KEY,
)
from bank.common.keys import (
    hash_key_material,
    load_agent_keys,
    load_egress_keys,
    load_service_keys,
)
from bank.common.servicing import ServicingPayload
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend, StorageTransaction
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.dispatch import SpecialistDispatcher
from bank.orchestrator.toolset import ServicingToolset
from bank.records.anchor import append_anchor, verify_anchors_against_events
from bank.records.chain import sign_event_hash
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.register_agents import build_specialist_card_dicts, register_all_via_http
from specialists.close_account.server import create_close_account_app
from specialists.mail_hold.server import create_mail_hold_app
from specialists.mail_hold.service import handle_mail_hold
from tests.conftest import make_sync_cp_client
from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card


def _customer_token(customer_id: str = "CUST001") -> str:
    return issue_identity_token(customer_id, "customer")


def _staff_token(sub: str, role: Role) -> str:
    return issue_identity_token(sub, role)


def _svc_key(name: str) -> str:
    return load_service_keys()[name]


def _agent_key(name: str) -> str:
    return str(load_agent_keys()[name]["key"])


def _egress_key(name: str) -> str:
    return load_egress_keys()[name]


async def _asgi_client(app: Any, base_url: str = "http://test") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=base_url,
    )


@pytest.mark.asyncio
async def test_e2_p1_1_four_eyes_not_forgeable_and_vendor_rejects_unsigned_card(
    tmp_path: Path,
) -> None:
    """1. Four-eyes cannot be forged via seed_approval, card/digest change resets to pending,
    vendor row rejects unsigned internal registration, and register_all_via_http goes through
    real dana review + coo second-approval HTTP routes.
    """
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    rec_http = await _asgi_client(
        create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
        "http://records",
    )
    rec_client = RecordsClient(http_client=rec_http, caller_service="control_plane")

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="core"),
    )
    await core_store.initialize()
    core_http = await _asgi_client(create_core_app(store=core_store), "http://core")
    core_client = CoreClient(http_client=core_http, caller_agent="control_plane")

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=rec_client,
        core_client=core_client,
    )
    await cp_store.initialize()
    cp_http = await _asgi_client(create_control_plane_app(store=cp_store), "http://control-plane")

    registrar_key = _svc_key("registrar")
    dana_token = _staff_token("dana", "risk")
    coo_token = _staff_token("coo", "coo")

    cards = {c["name"]: c for c in build_specialist_card_dicts()}
    mail_hold_card = cards["mail_hold"]

    # (a) Attempting to pass seed_approval=True on /catalog/register must NOT bypass pending status
    reg_resp = await cp_http.post(
        "/catalog/register",
        headers={HEADER_SERVICE_KEY: registrar_key},
        json={
            "card": mail_hold_card,
            "image_digest": "sha256:digest_v1",
            "seed_approval": True,
        },
    )
    assert reg_resp.status_code in (200, 422)
    if reg_resp.status_code == 422:
        reg_resp = await cp_http.post(
            "/catalog/register",
            headers={HEADER_SERVICE_KEY: registrar_key},
            json={
                "card": mail_hold_card,
                "image_digest": "sha256:digest_v1",
            },
        )
        assert reg_resp.status_code == 200
    assert reg_resp.json()["status"] == "pending"

    # Complete real 4-eyes approval as dana -> coo
    rev_resp = await cp_http.post(
        "/catalog/mail_hold/review",
        headers={HEADER_IDENTITY: dana_token},
        json={"decision": "approve", "data_scopes": {"mail_hold": []}},
    )
    assert rev_resp.status_code == 200
    coo_resp = await cp_http.post(
        "/catalog/mail_hold/second-approval",
        headers={HEADER_IDENTITY: coo_token},
        json={"decision": "approve"},
    )
    assert coo_resp.status_code == 200
    assert coo_resp.json()["status"] == "approved"

    # (b) Re-registering with a changed image_digest must reset status back to pending
    re_reg = await cp_http.post(
        "/catalog/register",
        headers={HEADER_SERVICE_KEY: registrar_key},
        json={
            "card": mail_hold_card,
            "image_digest": "sha256:digest_v2_changed",
        },
    )
    assert re_reg.status_code == 200
    assert re_reg.json()["status"] == "pending"

    # (c) Vendor row must never accept an unsigned internal card registration
    signed_vendor = build_python_signed_vendor_card(version="1.0.0")
    v_resp = await cp_http.post(
        "/catalog/vendor-cards",
        headers={HEADER_IDENTITY: dana_token},
        json={"card": signed_vendor, "image_digest": "sha256:vendor_v1", "seed_approval": True},
    )
    assert v_resp.status_code in (200, 422)
    if v_resp.status_code == 422:
        v_resp = await cp_http.post(
            "/catalog/vendor-cards",
            headers={HEADER_IDENTITY: dana_token},
            json={"card": signed_vendor, "image_digest": "sha256:vendor_v1"},
        )
        assert v_resp.status_code == 200
    assert v_resp.json()["status"] == "pending"

    unsigned_vendor = dict(signed_vendor)
    unsigned_vendor.pop("signatures", None)
    overwrite_vendor = await cp_http.post(
        "/catalog/register",
        headers={HEADER_SERVICE_KEY: registrar_key},
        json={
            "card": unsigned_vendor,
            "image_digest": "sha256:unsigned_fake",
        },
    )
    assert overwrite_vendor.status_code == 400

    # (d) Baseline replay refuses modified rows on cp_http; clean store accepts deployer baseline
    with pytest.raises(ServiceClientError) as exc_info:
        await register_all_via_http("http://control-plane", apply_baseline=True, client=cp_http)
    assert exc_info.value.status_code == 409

    fresh_cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=rec_client,
        core_client=core_client,
    )
    await fresh_cp_store.initialize()
    fresh_cp_http = await _asgi_client(
        create_control_plane_app(store=fresh_cp_store), "http://control-plane"
    )
    await register_all_via_http("http://control-plane", apply_baseline=True, client=fresh_cp_http)
    events = await rec_store.backend.select_rows("events", order_by="seq")
    baseline_actors = {
        f"{(e.get('actor') or {}).get('kind')}:{(e.get('actor') or {}).get('id')}"
        for e in events
        if e.get("type") == "catalog_baseline_approved"
    }
    assert "service:deployer" in baseline_actors

    await fresh_cp_http.aclose()
    await cp_http.aclose()
    await core_http.aclose()
    await rec_http.aclose()


@pytest.mark.asyncio
async def test_e2_p1_2_callers_fail_closed_on_service_client_errors_and_missing_artifact(
    tmp_path: Path,
) -> None:
    """2. ServiceClientError propagates instead of becoming a default across dispatch, toolset,
    blocked_attempt writes, partial card-cancel failure, missing records_client startup, and
    channel missing artifact.
    """
    # (a) CoreStore and ControlPlaneStore refuse to start without a records_client
    with pytest.raises(RuntimeError, match="records_client"):
        await CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=None).initialize()
    with pytest.raises(RuntimeError, match="records_client"):
        await ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA), records_client=None
        ).initialize()

    # Set up HTTP services
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_http = await _asgi_client(
        create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
        "http://records",
    )
    rec_cp = RecordsClient(http_client=rec_http, caller_service="control_plane")
    rec_core = RecordsClient(http_client=rec_http, caller_service="core")
    rec_orch = RecordsClient(http_client=rec_http, caller_service="orchestrator")

    core_store = CoreStore(backend=InMemoryBackend(CORE_METADATA), records_client=rec_core)
    await core_store.initialize()
    core_http = await _asgi_client(create_core_app(store=core_store), "http://core")
    core_client = CoreClient(http_client=core_http, caller_agent="orchestrator")

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=rec_cp,
        core_client=CoreClient(http_client=core_http, caller_agent="control_plane"),
    )
    await cp_store.initialize()
    cp_http = await _asgi_client(create_control_plane_app(store=cp_store), "http://control-plane")
    core_store.control_plane_client = ControlPlaneClient(http_client=cp_http, caller_service="core")

    # Broken 503 transport for negative tests
    async def _always_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "down", "code": "service_down"})

    broken_http = httpx.AsyncClient(
        transport=httpx.MockTransport(_always_503),
        base_url="http://broken",
    )
    broken_cp = ControlPlaneClient(http_client=broken_http, caller_service="orchestrator")
    broken_core = CoreClient(http_client=broken_http, caller_agent="orchestrator")
    broken_rec = RecordsClient(http_client=broken_http, caller_service="orchestrator")

    # (b) ServicingToolset raises ServiceClientError instead of returning empty catalog or handles
    toolset_broken_cp = ServicingToolset(
        control_plane_client=broken_cp,
        core_client=core_client,
        records_client=rec_orch,
    )
    with pytest.raises(ServiceClientError):
        await toolset_broken_cp.fetch_all_catalog()
    with pytest.raises(ServiceClientError):
        await toolset_broken_cp._fetch_approved_catalog()

    toolset_broken_core = ServicingToolset(
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="orchestrator"),
        core_client=broken_core,
        records_client=rec_orch,
    )
    with pytest.raises(ServiceClientError):
        await toolset_broken_core._fetch_customer_handles(
            "CUST001", _customer_token("CUST001"), request_id="req_1"
        )

    # (c) A failed blocked_attempt write fails the request in toolset and egress
    toolset_broken_rec = ServicingToolset(
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="orchestrator"),
        core_client=core_client,
        records_client=broken_rec,
    )

    class _DummyCtx:
        def __init__(self, state: dict[str, Any]) -> None:
            self.state = state

    ctx = _DummyCtx(
        {
            "customer_id": "CUST001",
            "conversation_id": "conv_1",
            "request_id": "req_1",
            "identity_token": _customer_token("CUST001"),
            "customer_handles": [],
        }
    )
    find_acc_tool = toolset_broken_rec._build_find_account_tool([], [])
    with pytest.raises(ServiceClientError):
        await find_acc_tool.func(description="acct_nonexistent", tool_context=ctx)

    egress_app_broken_rec = create_egress_app(
        records_client=RecordsClient(http_client=broken_http, caller_service="egress"),
        core_client=CoreClient(http_client=core_http, caller_agent="egress"),
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="egress"),
    )
    egress_broken_http = await _asgi_client(egress_app_broken_rec, "http://egress")
    eg_resp = await egress_broken_http.post(
        "/vendor/unallowed_vendor/a2a",
        headers={
            HEADER_EGRESS_KEY: _egress_key("orchestrator"),
            HEADER_IDENTITY: _customer_token("CUST001"),
        },
        json={
            "jsonrpc": "2.0",
            "id": "1",
            "method": "SendMessage",
            "params": {"message": {"parts": []}},
        },
    )
    assert eg_resp.status_code in (502, 503)

    # (d) Vendor routing by catalog kind only + lookup error stops the step
    dispatcher_broken_cp = SpecialistDispatcher(
        control_plane_client=broken_cp,
        records_client=rec_orch,
        core_client=core_client,
    )
    with pytest.raises(ServiceClientError):
        await dispatcher_broken_cp._is_vendor_agent("mail_hold")

    # (e) Failed card cancel during close_account is reported as a partial failure with handoff
    real_core_app = create_core_app(store=core_store)
    real_core_transport = httpx.ASGITransport(app=real_core_app)

    async def _core_fail_card_cancel(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cancel"):
            return httpx.Response(
                503, json={"detail": "card switch down", "code": "card_switch_down"}
            )
        return await real_core_transport.handle_async_request(request)

    flaky_core_http = httpx.AsyncClient(
        transport=httpx.MockTransport(_core_fail_card_cancel),
        base_url="http://core",
    )
    close_app = create_close_account_app(
        core_client=CoreClient(http_client=flaky_core_http, caller_agent="close_account"),
        records_client=RecordsClient(http_client=rec_http, caller_service="close_account"),
    )
    close_http = await _asgi_client(close_app, "http://close-account")
    close_disp = SpecialistDispatcher(
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="orchestrator"),
        records_client=rec_orch,
        core_client=core_client,
        specialist_clients={"close_account": close_http},
    )

    cust_token = _customer_token("CUST001")
    close_values = {
        "account_id": "ACC-1001",
        "payout_account_id": "ACC-1002",
        "amount": "5200.00",
        "reason": "voluntary",
    }
    approval_token = issue_approval_token(
        aud="close_account",
        sub="CUST001",
        act="close_account",
        values=close_values,
        steps=[{"type": "consent", "at": "2026-01-01T00:00:00Z"}],
        policy_hash="test_hash",
        request_id="req_close_partial",
        jti="jti_close_partial_1",
    )
    sr_close, _ = await close_disp.call_specialist(
        agent_name="close_account",
        agent_url="http://close-account",
        payload=ServicingPayload(mode="execute", skill="close_account", values=close_values),
        identity_token=cust_token,
        approval_token=approval_token,
        request_id="req_close_partial",
        conversation_id="conv_close",
    )
    assert sr_close.status != "completed"
    assert sr_close.code == "card_cancel_failed_partial"
    assert (sr_close.facts or {}).get("handoff_required") is True

    # (f) Channel treats a missing orchestrator artifact as "failed"
    async def _orch_no_artifact(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "rpc_1",
                "result": {
                    "id": "task_1",
                    "contextId": "conv_1",
                    "status": {"state": "completed"},
                    "artifacts": [],
                },
            },
        )

    orch_empty_http = httpx.AsyncClient(
        transport=httpx.MockTransport(_orch_no_artifact),
        base_url="http://orchestrator",
    )
    chan_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
    await chan_store.initialize()
    chan_app = create_channel_app(
        store=chan_store,
        orchestrator_http_client=orch_empty_http,
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="channel"),
        records_client=RecordsClient(http_client=rec_http, caller_service="channel"),
    )
    chan_http = await _asgi_client(chan_app, "http://channel")
    conv_create = await chan_http.post(
        "/conversations",
        headers={HEADER_IDENTITY: cust_token},
    )
    assert conv_create.status_code == 200
    conv_id = conv_create.json()["conversation_id"]
    chat_resp = await chan_http.post(
        f"/conversations/{conv_id}/messages",
        headers={HEADER_IDENTITY: cust_token},
        json={"message": "Freeze my debit card"},
    )
    assert chat_resp.status_code == 200
    assert chat_resp.json()["status"] == "failed"

    await chan_http.aclose()
    await orch_empty_http.aclose()
    await close_http.aclose()
    await flaky_core_http.aclose()
    await egress_broken_http.aclose()
    await broken_http.aclose()
    await cp_http.aclose()
    await core_http.aclose()
    await rec_http.aclose()


@pytest.mark.asyncio
async def test_e2_p1_3_transactions_base_exception_protocol_split_no_nesting_and_sqlite_concurrency(
    tmp_path: Path,
) -> None:
    """3. InMemory rolls back on BaseException, StorageBackend/StorageTransaction protocols are
    split, nested transaction() is rejected, and SQLite BEGIN IMMEDIATE keeps balance and OTP
    attempt counters safe across separate connections.
    """
    mem = InMemoryBackend(CORE_METADATA)
    await mem.initialize()

    # (a) StorageBackend is NOT a StorageTransaction instance
    assert isinstance(mem, StorageBackend)
    assert not isinstance(mem, StorageTransaction)

    # (b) InMemoryBackend commits on clean exit and rolls back on BaseException (CancelledError)
    async with mem.transaction() as tx:
        assert isinstance(tx, StorageTransaction)
        assert not isinstance(tx, StorageBackend)
        await tx.insert_row(
            "customers",
            {
                "customer_id": "CUST_COMMITTED",
                "username": "committed_user",
                "full_name": "Committed Row",
                "email": "c@example.com",
                "phone": "555-0001",
                "last_address_change_days": 99,
            },
        )
    assert await mem.select_one("customers", where={"customer_id": "CUST_COMMITTED"}) is not None

    with pytest.raises(asyncio.CancelledError):
        async with mem.transaction() as tx:
            await tx.insert_row(
                "customers",
                {
                    "customer_id": "CUST_DIRTY",
                    "username": "dirty_user",
                    "full_name": "Dirty Row",
                    "email": "d@example.com",
                    "phone": "555-0000",
                    "last_address_change_days": 99,
                },
            )
            raise asyncio.CancelledError()
    assert await mem.select_one("customers", where={"customer_id": "CUST_DIRTY"}) is None

    # (c) Nested transaction() is rejected
    async with mem.transaction():
        with pytest.raises(RuntimeError, match=r"[Nn]ested"):
            async with mem.transaction():
                pass

    # (d) Real concurrency tests on SqlBackend with separate connections (two engines on one file)
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_http = await _asgi_client(
        create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
        "http://records",
    )
    rec_core = RecordsClient(http_client=rec_http, caller_service="core")
    rec_cp = RecordsClient(http_client=rec_http, caller_service="control_plane")

    core_db_url = f"sqlite+aiosqlite:///{tmp_path / 'core_concurrent.db'}"
    core_store_1 = CoreStore(
        backend=SqlBackend(CORE_METADATA, core_db_url),
        records_client=rec_core,
    )
    await core_store_1.initialize()
    core_store_2 = CoreStore(
        backend=SqlBackend(CORE_METADATA, core_db_url),
        records_client=rec_core,
    )
    await core_store_2.initialize()

    core_http_1 = await _asgi_client(create_core_app(store=core_store_1), "http://core-1")
    core_http_2 = await _asgi_client(create_core_app(store=core_store_2), "http://core-2")

    cp_db_url = f"sqlite+aiosqlite:///{tmp_path / 'cp_concurrent.db'}"
    cp_store_1 = ControlPlaneStore(
        backend=SqlBackend(CONTROL_PLANE_METADATA, cp_db_url),
        records_client=rec_cp,
        core_client=CoreClient(http_client=core_http_1, caller_agent="control_plane"),
        otp_generator=lambda: "654321",
    )
    await cp_store_1.initialize()
    cp_store_2 = ControlPlaneStore(
        backend=SqlBackend(CONTROL_PLANE_METADATA, cp_db_url),
        records_client=rec_cp,
        core_client=CoreClient(http_client=core_http_2, caller_agent="control_plane"),
        otp_generator=lambda: "654321",
    )
    await cp_store_2.initialize()

    cp_http_1 = await _asgi_client(create_control_plane_app(store=cp_store_1), "http://cp-1")
    cp_http_2 = await _asgi_client(create_control_plane_app(store=cp_store_2), "http://cp-2")
    core_store_1.control_plane_client = ControlPlaneClient(
        http_client=cp_http_1, caller_service="core"
    )
    core_store_2.control_plane_client = ControlPlaneClient(
        http_client=cp_http_2, caller_service="core"
    )
    from vendor.phone_simulator.server import create_phone_simulator_app

    phone_http_conc = await _asgi_client(create_phone_simulator_app(), "http://phone-sim")
    egress_http_conc = await _asgi_client(
        create_egress_app(
            control_plane_client=ControlPlaneClient(http_client=cp_http_1, caller_service="egress"),
            records_client=RecordsClient(http_client=rec_http, caller_service="egress"),
            core_client=CoreClient(http_client=core_http_1, caller_agent="egress"),
            phone_simulator_client=phone_http_conc,
        ),
        "http://egress-conc",
    )
    cp_store_1.egress_client = EgressClient(
        http_client=egress_http_conc, caller_agent="control_plane"
    )
    cp_store_2.egress_client = EgressClient(
        http_client=egress_http_conc, caller_agent="control_plane"
    )

    cust_token = _customer_token("CUST001")
    agent_key_addr = _agent_key("address_change")
    addr_body = {
        "street": "742 Evergreen Ter",
        "city": "Springfield",
        "state": "IL",
        "zip_code": "62704",
        "replace_mailing": False,
    }
    addr_token = issue_approval_token(
        aud="address_change",
        sub="CUST001",
        act="address_change",
        values=addr_body,
        steps=[{"type": "consent", "at": "2026-01-01T00:00:00Z"}],
        policy_hash="test_hash",
        request_id="req_race_addr",
        jti="jti_race_single_use",
    )
    headers_addr = {
        HEADER_IDENTITY: cust_token,
        HEADER_AGENT_KEY: agent_key_addr,
        HEADER_APPROVAL: addr_token,
        HEADER_REQUEST_ID: "req_race_addr",
        HEADER_CONVERSATION_ID: "conv_race",
    }
    r1, r2 = await asyncio.gather(
        core_http_1.post("/customers/CUST001/address", headers=headers_addr, json=addr_body),
        core_http_2.post("/customers/CUST001/address", headers=headers_addr, json=addr_body),
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]

    # Concurrent money transfer with same token across separate connections ->
    # exactly one succeeds (200 vs 409) and money moves ONCE
    agent_key_close = _agent_key("close_account")
    tx_payload = {
        "to_account_id": "ACC-1002",
        "amount": "100.00",
        "reason": "voluntary",
    }
    tx_token = issue_approval_token(
        aud="close_account",
        sub="CUST001",
        act="close_account",
        values={
            "account_id": "ACC-1001",
            "payout_account_id": "ACC-1002",
            "amount": "100.00",
            "reason": "voluntary",
        },
        steps=[{"type": "consent", "at": "2026-01-01T00:00:00Z"}],
        policy_hash="test_hash",
        request_id="req_race_tx",
        jti="jti_race_transfer_once",
        allowed_steps=["transfer"],
    )
    headers_tx = {
        HEADER_IDENTITY: cust_token,
        HEADER_AGENT_KEY: agent_key_close,
        HEADER_APPROVAL: tx_token,
        HEADER_REQUEST_ID: "req_race_tx",
        HEADER_CONVERSATION_ID: "conv_race",
    }
    t1, t2 = await asyncio.gather(
        core_http_1.post("/accounts/ACC-1001/transfer", headers=headers_tx, json=tx_payload),
        core_http_2.post("/accounts/ACC-1001/transfer", headers=headers_tx, json=tx_payload),
    )
    assert sorted([t1.status_code, t2.status_code]) == [200, 409]
    acct_1001 = await core_store_1.backend.select_one("accounts", where={"account_id": "ACC-1001"})
    acct_1002 = await core_store_1.backend.select_one("accounts", where={"account_id": "ACC-1002"})
    assert acct_1001 is not None and acct_1002 is not None
    assert str(acct_1001["balance"]) == "5100.00"
    assert str(acct_1002["balance"]) == "15100.00"

    # Parallel wrong OTP codes across 2 separate ControlPlaneStore SqlBackend connections

    create_resp = await cp_http_1.post(
        "/approvals",
        headers={
            HEADER_SERVICE_KEY: _svc_key("orchestrator"),
            HEADER_IDENTITY: cust_token,
        },
        json={
            "request_id": "req_otp_race",
            "conversation_id": "conv_otp_race",
            "customer_id": "CUST001",
            "action": "address_change",
            "specialist": "address_change",
            "values": addr_body,
            "facts": {},
        },
    )
    assert create_resp.status_code == 200
    approval_id = create_resp.json()["approval_id"]

    await cp_http_1.post(
        f"/approvals/{approval_id}/consent",
        headers={HEADER_IDENTITY: cust_token},
        json={"accepted": True},
    )
    await cp_http_1.post(
        f"/approvals/{approval_id}/otp/send",
        headers={
            HEADER_SERVICE_KEY: _svc_key("channel"),
            HEADER_IDENTITY: cust_token,
        },
        json={"phone": "555-0101"},
    )

    await asyncio.gather(
        cp_http_1.post(
            f"/approvals/{approval_id}/otp/verify",
            headers={HEADER_IDENTITY: cust_token},
            json={"code": "000001"},
        ),
        cp_http_2.post(
            f"/approvals/{approval_id}/otp/verify",
            headers={HEADER_IDENTITY: cust_token},
            json={"code": "000002"},
        ),
        cp_http_1.post(
            f"/approvals/{approval_id}/otp/verify",
            headers={HEADER_IDENTITY: cust_token},
            json={"code": "000003"},
        ),
    )
    row = await cp_store_1.backend.select_one("approvals", where={"approval_id": approval_id})
    assert row is not None
    assert row["otp_attempts"] == 3
    assert row["status"] == "locked"

    await cp_http_1.aclose()
    await cp_http_2.aclose()
    await egress_http_conc.aclose()
    await phone_http_conc.aclose()
    await core_http_1.aclose()
    await core_http_2.aclose()
    await rec_http.aclose()
    await core_store_1.backend.close()
    await core_store_2.backend.close()
    await cp_store_1.backend.close()
    await cp_store_2.backend.close()


@pytest.mark.asyncio
async def test_e2_p1_4_narrowed_service_keys_and_service_key_revocation(
    tmp_path: Path,
) -> None:
    """4. Core customer facts/handles require customer x-fs-identity; channel key cannot read
    approvals or trigger OTP for anyone but the token's customer; records enforces per-writer
    event types; control plane and records check service-key revocation.
    """
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=RecordsClient(
            http_client=await _asgi_client(
                create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
                "http://records",
            ),
            caller_service="control_plane",
        ),
    )
    await cp_store.initialize()
    cp_http = await _asgi_client(create_control_plane_app(store=cp_store), "http://control-plane")

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_client=RecordsClient(
            http_client=await _asgi_client(
                create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
                "http://records",
            ),
            caller_service="core",
        ),
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="core"),
    )
    await core_store.initialize()
    core_http = await _asgi_client(create_core_app(store=core_store), "http://core")
    cp_store._core_client = CoreClient(http_client=core_http, caller_agent="control_plane")

    rec_app = create_records_app(
        store=rec_store,
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="records"),
    )
    rec_http = await _asgi_client(rec_app, "http://records")

    # (a) Core facts and handles without customer x-fs-identity must be refused (401)
    facts_no_id = await core_http.get(
        "/customers/CUST001/facts",
        headers={
            HEADER_AGENT_KEY: _agent_key("control_plane"),
        },
    )
    assert facts_no_id.status_code == 401

    handles_no_id = await core_http.get(
        "/customers/CUST001/handles",
        params={"conversation_id": "conv_1"},
        headers={
            HEADER_AGENT_KEY: _agent_key("control_plane"),
        },
    )
    assert handles_no_id.status_code == 401

    # (b) Channel service key cannot read approvals or trigger OTP without matching customer token
    cust1_token = _customer_token("CUST001")
    cust2_token = _customer_token("CUST002")
    create_resp = await cp_http.post(
        "/approvals",
        headers={
            HEADER_SERVICE_KEY: _svc_key("orchestrator"),
            HEADER_IDENTITY: cust1_token,
        },
        json={
            "request_id": "req_narrow",
            "conversation_id": "conv_narrow",
            "customer_id": "CUST001",
            "action": "address_change",
            "specialist": "address_change",
            "values": {
                "new_address": {
                    "street": "10 Main St",
                    "city": "Springfield",
                    "state": "IL",
                    "zip": "62701",
                }
            },
            "facts": {},
        },
    )
    assert create_resp.status_code == 200
    approval_id = create_resp.json()["approval_id"]

    get_no_id = await cp_http.get(
        f"/approvals/{approval_id}",
        headers={HEADER_SERVICE_KEY: _svc_key("channel")},
    )
    assert get_no_id.status_code in (401, 403)

    get_wrong_cust = await cp_http.get(
        f"/approvals/{approval_id}",
        headers={
            HEADER_SERVICE_KEY: _svc_key("channel"),
            HEADER_IDENTITY: cust2_token,
        },
    )
    assert get_wrong_cust.status_code == 403

    otp_wrong_cust = await cp_http.post(
        f"/approvals/{approval_id}/otp/send",
        headers={
            HEADER_SERVICE_KEY: _svc_key("channel"),
            HEADER_IDENTITY: cust2_token,
        },
        json={"phone": "555-0101"},
    )
    assert otp_wrong_cust.status_code == 403

    # (c) Records accepts only the event types each writer owns
    forged_event = await rec_http.post(
        "/events",
        headers={HEADER_SERVICE_KEY: _svc_key("egress")},
        json={
            "request_id": "req_forged",
            "conversation_id": "conv_forged",
            "trace_id": "tr_forged",
            "customer_id": "CUST001",
            "actor": {"kind": "service", "id": "egress"},
            "type": "token_issued",
            "data": {"jti": "jti_forged", "action": "close_account", "agent": "close_account"},
        },
    )
    assert forged_event.status_code == 403

    # (d) Revoking a service key is enforced by both Control Plane and Records
    egress_svc_key = _svc_key("egress")
    await cp_store.revoke_key_hash(
        key_hash=hash_key_material(egress_svc_key),
        agent_name="egress",
        reason="compromised",
    )

    cp_revoked = await cp_http.get(
        "/catalog",
        headers={HEADER_SERVICE_KEY: egress_svc_key},
    )
    assert cp_revoked.status_code == 403

    rec_revoked = await rec_http.post(
        "/events",
        headers={HEADER_SERVICE_KEY: egress_svc_key},
        json={
            "request_id": "req_rev",
            "conversation_id": "conv_rev",
            "trace_id": "tr_rev",
            "customer_id": "CUST001",
            "actor": {"kind": "service", "id": "egress"},
            "type": "blocked_attempt",
            "data": {"reason": "test"},
        },
    )
    assert rec_revoked.status_code == 403

    await rec_http.aclose()
    await cp_http.aclose()
    await core_http.aclose()


@pytest.mark.asyncio
async def test_e2_p1_5_records_evidence_purge_redacted_otp_per_request_sanctions_and_fund(
    tmp_path: Path,
) -> None:
    """5. Records sets versions itself, signs the purge table, keeps OTP codes out of records
    notice bodies, scopes OTP reuse per request, computes sanctions_hit from Core data, and
    refuses fund once (jti, 'open') exists.
    """
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    rec_http = await _asgi_client(
        create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
        "http://records",
    )

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="core"),
    )
    await core_store.initialize()
    core_http = await _asgi_client(create_core_app(store=core_store), "http://core")

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=RecordsClient(http_client=rec_http, caller_service="control_plane"),
        core_client=CoreClient(http_client=core_http, caller_agent="control_plane"),
        otp_generator=lambda: "789012",
    )
    await cp_store.initialize()
    cp_http = await _asgi_client(
        create_control_plane_app(store=cp_store),
        "http://control-plane",
    )
    core_store.control_plane_client = ControlPlaneClient(http_client=cp_http, caller_service="core")
    from vendor.phone_simulator.server import create_phone_simulator_app

    phone_http_p5 = await _asgi_client(create_phone_simulator_app(), "http://phone-sim")
    egress_http_p5 = await _asgi_client(
        create_egress_app(
            control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="egress"),
            records_client=RecordsClient(http_client=rec_http, caller_service="egress"),
            core_client=CoreClient(http_client=core_http, caller_agent="egress"),
            phone_simulator_client=phone_http_p5,
        ),
        "http://egress-p5",
    )
    cp_store.egress_client = EgressClient(http_client=egress_http_p5, caller_agent="control_plane")

    # (a) Records ignores caller-supplied versions
    ev_resp = await rec_http.post(
        "/events",
        headers={HEADER_SERVICE_KEY: _svc_key("orchestrator")},
        json={
            "request_id": "req_ver_1",
            "conversation_id": "conv_ver_1",
            "trace_id": "tr_ver_1",
            "customer_id": "CUST001",
            "actor": {"kind": "service", "id": "orchestrator"},
            "type": "request_started",
            "data": {"message": "hi"},
            "versions": {"policy_hash": "forged_policy_hash", "model_upstream": "forged_upstream"},
        },
    )
    assert ev_resp.status_code == 200
    assert ev_resp.json()["versions"]["policy_hash"] != "forged_policy_hash"
    assert ev_resp.json()["versions"]["model_upstream"] != "forged_upstream"

    # (b) Retention purge table is signed and verified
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
        "/retention/purge",
        headers={HEADER_SERVICE_KEY: _svc_key("control_plane")},
    )
    assert purge_resp.status_code == 200
    purge_rows = await rec_store.backend.select_rows("retention_purges")
    assert len(purge_rows) == 1
    assert purge_rows[0].get("row_hash")
    assert purge_rows[0].get("sig")

    # Tampering with retention_purges must fail verify_all
    await rec_store.backend.update_rows(
        "retention_purges", where={"id": purge_rows[0]["id"]}, values={"purged_count": 999}
    )
    verify_after_tamper = await rec_store.verify_all()
    assert verify_after_tamper["valid"] is False
    await rec_store.backend.update_rows(
        "retention_purges", where={"id": purge_rows[0]["id"]}, values={"purged_count": 1}
    )

    # (c) OTP codes never appear in records notice bodies ("code sent to phone ending 0101")
    cust1_token = _customer_token("CUST001")
    new_addr = {"street": "10 Main St", "city": "Springfield", "state": "IL", "zip": "62701"}
    ap1 = await cp_http.post(
        "/approvals",
        headers={
            HEADER_SERVICE_KEY: _svc_key("orchestrator"),
            HEADER_IDENTITY: cust1_token,
        },
        json={
            "request_id": "req_otp_w1",
            "conversation_id": "conv_shared_window",
            "customer_id": "CUST001",
            "action": "address_change",
            "specialist": "address_change",
            "values": new_addr,
            "facts": {},
        },
    )
    assert ap1.status_code == 200
    ap1_id = ap1.json()["approval_id"]

    await cp_http.post(
        f"/approvals/{ap1_id}/consent",
        headers={HEADER_IDENTITY: cust1_token},
        json={"decision": "approve"},
    )
    await cp_http.post(
        f"/approvals/{ap1_id}/otp/send",
        headers={
            HEADER_SERVICE_KEY: _svc_key("channel"),
            HEADER_IDENTITY: cust1_token,
        },
        json={},
    )
    rec_notices = await rec_store.list_notices(customer_id="CUST001")
    assert len(rec_notices) >= 1
    latest_notice_body = rec_notices[-1]["body"]
    assert "789012" not in latest_notice_body
    assert "code sent to phone ending 0101" in latest_notice_body.lower()

    # Verify OTP on req_otp_w1
    v_ok = await cp_http.post(
        f"/approvals/{ap1_id}/otp/verify",
        headers={HEADER_IDENTITY: cust1_token},
        json={"code": "789012"},
    )
    assert v_ok.status_code == 200
    assert v_ok.json()["approval_status"] == "approved"

    # (d) OTP reuse window is per request: same request_id reuses OTP, new request_id requires OTP
    ap_same_req = await cp_http.post(
        "/approvals",
        headers={
            HEADER_SERVICE_KEY: _svc_key("orchestrator"),
            HEADER_IDENTITY: cust1_token,
        },
        json={
            "request_id": "req_otp_w1",
            "conversation_id": "conv_shared_window",
            "customer_id": "CUST001",
            "action": "close_account",
            "specialist": "close_account",
            "values": {
                "account_id": "ACC-1001",
                "payout_account_id": "ACC-1002",
                "reason": "voluntary",
            },
            "facts": {},
        },
    )
    assert ap_same_req.status_code == 200
    completed_same_req = {s["type"] for s in ap_same_req.json()["completed_steps"]}
    assert "otp" in completed_same_req

    ap_new_req = await cp_http.post(
        "/approvals",
        headers={
            HEADER_SERVICE_KEY: _svc_key("orchestrator"),
            HEADER_IDENTITY: cust1_token,
        },
        json={
            "request_id": "req_otp_w2_different_request",
            "conversation_id": "conv_shared_window",
            "customer_id": "CUST001",
            "action": "close_account",
            "specialist": "close_account",
            "values": {
                "account_id": "ACC-1001",
                "payout_account_id": "ACC-1002",
                "reason": "voluntary",
            },
            "facts": {},
        },
    )
    assert ap_new_req.status_code == 200
    completed_new_req = {s["type"] for s in ap_new_req.json()["completed_steps"]}
    assert "otp" not in completed_new_req

    # (e) sanctions_hit is computed from Core data, not trusted from caller facts
    await core_store.backend.update_rows(
        "customers",
        where={"customer_id": "CUST003"},
        values={"full_name": "Viktor Dragunov"},
    )
    cust3_token = _customer_token("CUST003")  # Viktor Dragunov (on config/sanctions.yaml)
    sanc_resp = await cp_http.post(
        "/policy/decide",
        headers={
            HEADER_SERVICE_KEY: _svc_key("orchestrator"),
            HEADER_IDENTITY: cust3_token,
        },
        json={
            "request_id": "req_sanc_override",
            "conversation_id": "conv_sanc",
            "customer_id": "CUST003",
            "action": "open_account",
            "values": {
                "account_type": "savings",
                "funding_account_id": "ACC-3001",
                "initial_deposit": "500.00",
            },
            "facts": {"sanctions_hit": False, "deposit": "500.00"},
        },
    )
    assert sanc_resp.status_code == 200
    assert sanc_resp.json()["stopped"] is True
    assert "sanctions" in str(sanc_resp.json()["reasons"]).lower()

    # (f) Refuse fund once (jti, "open") exists in Core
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
        HEADER_IDENTITY: cust1_token,
        HEADER_AGENT_KEY: _agent_key("open_account"),
        HEADER_APPROVAL: open_token,
        HEADER_IDEMPOTENCY_STEP: "open",
        HEADER_REQUEST_ID: "req_fund_order",
        HEADER_CONVERSATION_ID: "conv_fund_order",
    }
    open_resp = await core_http.post(
        "/accounts/open",
        headers=open_headers,
        json=open_values,
    )
    assert open_resp.status_code == 200

    fund_headers = {**open_headers, HEADER_IDEMPOTENCY_STEP: "fund"}
    fund_after_open_resp = await core_http.post(
        "/accounts/open/fund",
        headers=fund_headers,
        json=open_values,
    )
    assert fund_after_open_resp.status_code == 409

    await egress_http_p5.aclose()
    await phone_http_p5.aclose()
    await cp_http.aclose()
    await core_http.aclose()
    await rec_http.aclose()


@pytest.mark.asyncio
async def test_e2_p1_6_anchors_startup_schedule_24h_freshness_and_auditor_via_egress(
    tmp_path: Path,
) -> None:
    """6. Records writes an anchor at startup and on a schedule, auditor_check requires an
    anchor younger than 24 hours, and /auditor-check fetches vendor reconciliation through egress.
    """
    anchor_file = tmp_path / "anchors.log"
    rec_store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA), anchor_path=anchor_file)
    await rec_store.initialize()

    async def _vendor_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/reconciliation":
            return httpx.Response(200, json={"calls": [], "cards": {}})
        return httpx.Response(404)

    vendor_http = httpx.AsyncClient(
        transport=httpx.MockTransport(_vendor_handler),
        base_url="http://card-vendor",
    )

    cp_store = ControlPlaneStore(
        backend=InMemoryBackend(CONTROL_PLANE_METADATA),
        records_client=RecordsClient(
            http_client=await _asgi_client(
                create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
                "http://records",
            ),
            caller_service="control_plane",
        ),
    )
    await cp_store.initialize()
    cp_http = await _asgi_client(create_control_plane_app(store=cp_store), "http://control-plane")

    core_store = CoreStore(
        backend=InMemoryBackend(CORE_METADATA),
        records_client=RecordsClient(
            http_client=await _asgi_client(
                create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
                "http://records",
            ),
            caller_service="core",
        ),
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="core"),
    )
    await core_store.initialize()
    core_http = await _asgi_client(create_core_app(store=core_store), "http://core")
    cp_store._core_client = CoreClient(http_client=core_http, caller_agent="control_plane")

    egress_app = create_egress_app(
        records_client=RecordsClient(
            http_client=await _asgi_client(
                create_records_app(store=rec_store, control_plane_client=make_sync_cp_client()),
                "http://records",
            ),
            caller_service="egress",
        ),
        core_client=CoreClient(http_client=core_http, caller_agent="egress"),
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="egress"),
        vendor_clients={"card_services": vendor_http},
    )
    egress_http = await _asgi_client(egress_app, "http://egress")

    rec_app = create_records_app(
        store=rec_store,
        core_client=CoreClient(http_client=core_http, caller_agent="records"),
        control_plane_client=ControlPlaneClient(http_client=cp_http, caller_service="records"),
        egress_client=EgressClient(http_client=egress_http, caller_agent="records"),
    )

    # (a) Anchor writer writes an anchor; /auditor-check fetches vendor reconciliation via egress
    from scripts.anchor_writer import write_anchor_once
    from scripts.register_agents import apply_baseline_to_store
    from tests.contracts.test_card_vendor_contract import build_python_signed_vendor_card

    await apply_baseline_to_store(
        cp_store,
        vendor_card=build_python_signed_vendor_card("1"),
    )
    async with rec_app.router.lifespan_context(rec_app):
        rec_http = await _asgi_client(rec_app, "http://records")
        await write_anchor_once(records_client=rec_http, anchor_path=anchor_file)
        assert anchor_file.exists()
        auditor_token = _staff_token("auditor1", "auditor")
        check_resp = await rec_http.get(
            "/auditor-check",
            headers={HEADER_IDENTITY: auditor_token},
        )
        assert check_resp.status_code == 200
        assert check_resp.json()["passed"] is True
        await rec_http.aclose()

    # (b) An anchor older than 24 hours fails verification
    stale_anchor_file = tmp_path / "stale_anchors.log"
    stale_time = (datetime.now(UTC) - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
    append_anchor(
        seq=0,
        head_hash="GENESIS",
        sig=sign_event_hash("GENESIS"),
        at=stale_time,
        anchor_path=stale_anchor_file,
    )
    stale_res = verify_anchors_against_events([], anchor_path=stale_anchor_file)
    assert stale_res["anchors_valid"] is False

    await egress_http.aclose()
    await cp_http.aclose()
    await core_http.aclose()
    await vendor_http.aclose()


@pytest.mark.asyncio
async def test_e2_p1_7_lifespan_closes_client_pools_and_mail_hold_uses_shared_client(
    tmp_path: Path,
) -> None:
    """7. handle_mail_hold refuses per-call client creation when core_client is None, and app
    lifespan closes client connection pools on shutdown.
    """
    with pytest.raises((TypeError, ValueError, RuntimeError)):
        await handle_mail_hold(
            ServicingPayload(
                mode="execute",
                skill="mail_hold",
                values={"start_date": "2026-06-01", "end_date": "2026-06-10"},
            ),
            {"identity_token": _customer_token("CUST001"), "request_id": "req_1"},
            core_client=None,
        )

    mh_app = create_mail_hold_app(
        core_url="http://localhost:8020",
        records_url="http://localhost:8010",
    )
    async with mh_app.router.lifespan_context(mh_app):
        clients = getattr(mh_app.state, "clients", [])
        assert len(clients) >= 1
        assert all(not c._client.is_closed for c in clients)
    assert all(c._client.is_closed for c in clients)
