"""Tests for the channel gateway service."""

import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agents.gateway.adapters.base import InboundMessage
from agents.gateway.adapters.web import WebAdapter
from agents.gateway.identity import IdentityResolver
from agents.gateway.response_router import SESSION_TTL_SECONDS, ResponseRouter

# ── Identity Resolver ──────────────────────────────────────────

IDENTITY_YAML = Path(__file__).parent.parent / "config" / "identity.yaml"


class TestIdentityResolver:
    def test_resolve_known_user(self):
        resolver = IdentityResolver(IDENTITY_YAML)
        assert resolver.resolve("web", "session_jsmith") == "CUST001"
        assert resolver.resolve("slack", "U04MJONES") == "CUST002"
        assert resolver.resolve("email", "bob.wilson@example.com") == "CUST003"

    def test_resolve_unknown_user(self):
        resolver = IdentityResolver(IDENTITY_YAML)
        assert resolver.resolve("web", "unknown_session") is None
        assert resolver.resolve("sms", "5551234567") is None

    def test_resolve_wrong_channel(self):
        resolver = IdentityResolver(IDENTITY_YAML)
        # Right user ID, wrong channel
        assert resolver.resolve("slack", "session_jsmith") is None


# ── Response Router ────────────────────────────────────────────

class TestResponseRouter:
    def test_register_and_get_route(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        route = router.get_route("t1")
        assert route is not None
        assert route.channel == "web"
        assert route.channel_user_id == "u1"

    def test_active_sessions_tracking(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        router.register(
            task_id="t2", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        sessions = router.get_active_sessions("C001")
        assert "t1" in sessions
        assert "t2" in sessions
        assert len(sessions) == 2
        assert router.get_active_sessions("C999") == []

    def test_update_channel(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        router.update_channel(
            task_id="t1", channel="slack", channel_user_id="U04ABC",
        )
        route = router.get_route("t1")
        assert route.channel == "slack"
        assert route.channel_user_id == "U04ABC"

    def test_clear_task(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        router.clear_task("t1", "C001")
        assert router.get_route("t1") is None
        assert router.get_active_sessions("C001") == []

    def test_clear_one_session_keeps_others(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        router.register(
            task_id="t2", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        router.clear_task("t1", "C001")
        assert router.get_route("t1") is None
        assert router.get_route("t2") is not None
        assert router.get_active_sessions("C001") == ["t2"]

    def test_resolve_session_explicit_task_id(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        resolved = router.resolve_session("C001", "web", explicit_task_id="t1")
        assert resolved == "t1"

    def test_resolve_session_wrong_customer(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        resolved = router.resolve_session("C002", "web", explicit_task_id="t1")
        assert resolved is None

    def test_resolve_session_thread(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="slack", channel_user_id="U04ABC",
            thread_id="1234567890.123",
        )
        resolved = router.resolve_session("C001", "slack", thread_id="1234567890.123")
        assert resolved == "t1"

    def test_resolve_session_no_match(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="web", channel_user_id="u1",
        )
        # No explicit task_id, no thread_id → new session
        resolved = router.resolve_session("C001", "web")
        assert resolved is None

    def test_session_expiry(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="slack", channel_user_id="U04ABC",
            thread_id="old-thread",
        )
        # Simulate expiry by backdating last_activity
        entry = router.get_route("t1")
        entry.last_activity = time.monotonic() - SESSION_TTL_SECONDS - 1

        # Thread should no longer resolve
        resolved = router.resolve_session("C001", "slack", thread_id="old-thread")
        assert resolved is None
        # Entry should be cleaned up
        assert router.get_route("t1") is None
        assert router.get_active_sessions("C001") == []

    def test_clear_task_removes_thread_mapping(self):
        router = ResponseRouter()
        router.register(
            task_id="t1", customer_id="C001",
            channel="slack", channel_user_id="U04ABC",
            thread_id="my-thread",
        )
        router.clear_task("t1", "C001")
        # Thread mapping should be gone
        resolved = router.resolve_session("C001", "slack", thread_id="my-thread")
        assert resolved is None


# ── Web Adapter ────────────────────────────────────────────────

class TestWebAdapter:
    def test_parse_message(self):
        adapter = WebAdapter()
        msg = adapter.parse_message({
            "text": "change my address",
            "channel_user_id": "session_abc",
            "message_id": "msg-1",
        })
        assert isinstance(msg, InboundMessage)
        assert msg.text == "change my address"
        assert msg.channel == "web"
        assert msg.channel_user_id == "session_abc"
        assert msg.channel_message_id == "msg-1"

    def test_parse_message_with_thread_id(self):
        adapter = WebAdapter()
        msg = adapter.parse_message({
            "text": "yes confirm",
            "channel_user_id": "session_abc",
            "thread_id": "thread-123",
        })
        assert msg.thread_id == "thread-123"

    def test_channel_name(self):
        assert WebAdapter().channel_name == "web"


# ── Gateway Server ─────────────────────────────────────────────

@pytest.fixture
async def gateway_client():
    from agents.gateway.a2a_client import A2AClient
    from agents.gateway.identity import IdentityResolver
    from agents.gateway.response_router import ResponseRouter
    from agents.gateway.server import app

    # Set up app state that lifespan normally provides
    app.state.identity = IdentityResolver()
    app.state.router = ResponseRouter()
    app.state.a2a_client = A2AClient()
    app.state.http_client = httpx.AsyncClient()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    await app.state.http_client.aclose()


async def test_gateway_health(gateway_client):
    resp = await gateway_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_gateway_unknown_user(gateway_client):
    resp = await gateway_client.post("/message", json={
        "text": "hello",
        "channel": "web",
        "channel_user_id": "unknown_session",
    })
    assert resp.status_code == 403


async def test_gateway_forwards_message(gateway_client):
    """Gateway resolves identity and forwards to command agent."""
    mock_response = {"response": "I can help with that."}

    with patch(
        "agents.gateway.a2a_client.A2AClient.send_message",
        new_callable=AsyncMock,
        return_value=mock_response,
    ):
        resp = await gateway_client.post("/message", json={
            "text": "change my address",
            "channel": "web",
            "channel_user_id": "session_jsmith",
        })

    assert resp.status_code == 200
    data = resp.json()
    assert data["response"] == "I can help with that."
    assert data["customer_id"] == "CUST001"
    assert data["channel"] == "web"


async def test_gateway_concurrent_sessions(gateway_client):
    """Two messages from same customer without task_id create separate sessions."""
    call_count = 0

    async def mock_send(customer_id, text, http_client, task_id=None):
        nonlocal call_count
        call_count += 1
        return {"response": f"Response {call_count}", "task_id": f"task-{call_count}"}

    with patch.object(
        gateway_client._transport.app.state.a2a_client,
        "send_message",
        side_effect=mock_send,
    ):
        resp1 = await gateway_client.post("/message", json={
            "text": "change my address to 123 Main St",
            "channel": "web",
            "channel_user_id": "session_jsmith",
        })
        resp2 = await gateway_client.post("/message", json={
            "text": "hold my mail next week",
            "channel": "web",
            "channel_user_id": "session_jsmith",
        })

    # Different task_ids — two independent sessions
    assert resp1.json()["task_id"] != resp2.json()["task_id"]


async def test_gateway_explicit_task_id_followup(gateway_client):
    """Passing task_id continues the same session."""
    mock_response = {"response": "Got it.", "task_id": "task-abc"}

    with patch(
        "agents.gateway.a2a_client.A2AClient.send_message",
        new_callable=AsyncMock,
        return_value=mock_response,
    ):
        # First message — new session
        resp1 = await gateway_client.post("/message", json={
            "text": "change my address",
            "channel": "web",
            "channel_user_id": "session_jsmith",
        })
        task_id = resp1.json()["task_id"]

        # Follow-up with explicit task_id
        resp2 = await gateway_client.post("/message", json={
            "text": "123 Main St, NY 10001",
            "channel": "web",
            "channel_user_id": "session_jsmith",
            "task_id": task_id,
        })

    assert resp2.json()["task_id"] == task_id


async def test_gateway_cross_channel_followup_with_task_id(gateway_client):
    """Follow-up from different channel with explicit task_id reuses the session."""
    mock_response = {"response": "Got it.", "task_id": "task-xyz"}

    with patch(
        "agents.gateway.a2a_client.A2AClient.send_message",
        new_callable=AsyncMock,
        return_value=mock_response,
    ):
        # First message on web
        resp1 = await gateway_client.post("/message", json={
            "text": "change my address to 123 Main St",
            "channel": "web",
            "channel_user_id": "session_jsmith",
        })
        task_id = resp1.json()["task_id"]

        # Follow-up on slack with explicit task_id
        resp2 = await gateway_client.post("/message", json={
            "text": "yes confirm that",
            "channel": "slack",
            "channel_user_id": "U04JSMITH",
            "task_id": task_id,
        })

    assert resp2.json()["task_id"] == task_id
    assert resp2.json()["channel"] == "slack"


async def test_gateway_thread_based_followup(gateway_client):
    """Messages with same thread_id resolve to same session."""
    mock_response = {"response": "Got it.", "task_id": "task-thread"}

    with patch(
        "agents.gateway.a2a_client.A2AClient.send_message",
        new_callable=AsyncMock,
        return_value=mock_response,
    ):
        resp1 = await gateway_client.post("/message", json={
            "text": "change my address",
            "channel": "slack",
            "channel_user_id": "U04JSMITH",
            "thread_id": "1234567890.123",
        })
        resp2 = await gateway_client.post("/message", json={
            "text": "yes confirm",
            "channel": "slack",
            "channel_user_id": "U04JSMITH",
            "thread_id": "1234567890.123",
        })

    assert resp1.json()["task_id"] == resp2.json()["task_id"]


async def test_gateway_form_submission(gateway_client):
    """Gateway forwards form submissions to command agent."""
    mock_response = {"response": "Address updated."}

    with patch(
        "agents.gateway.a2a_client.A2AClient.send_form",
        new_callable=AsyncMock,
        return_value=mock_response,
    ):
        resp = await gateway_client.post("/message", json={
            "text": "",
            "channel": "web",
            "channel_user_id": "session_jsmith",
            "input_mode": "form",
            "workflow_type": "address_change",
            "form_data": {"street": "123 Main St", "city": "NY"},
        })

    assert resp.status_code == 200
    assert resp.json()["response"] == "Address updated."
