"""Tests for command agent — LlmAgent with A2A tools."""

import inspect
from unittest.mock import MagicMock, patch

import pytest

import agents.command.agent as agent_mod
from agents.command.agent import (
    _before_agent_callback,
    _instruction,
    _make_agent_tool,
    _send_a2a,
    build_agent_tools,
    root_agent,
)
from agents.command.discovery import AgentDiscovery
from agents.common.storage import Storage

SAMPLE_AGENTS = {
    "address_change": {
        "name": "address_change",
        "url": "http://localhost:8201",
        "version": "1.0.0",
        "description": "Updates a customer's address",
        "capabilities": {},
        "skills": [],
        "extensions": {
            "display_name": "Address Change",
            "risk_level": "low",
            "input_schema": {
                "type": "object",
                "required": ["customer_id", "street", "city", "state", "zip_code"],
                "properties": {
                    "customer_id": {"type": "string"},
                    "street": {"type": "string", "description": "Street address"},
                    "city": {"type": "string", "description": "City name"},
                    "state": {"type": "string", "description": "State code"},
                    "zip_code": {"type": "string", "description": "ZIP code"},
                    "effective_date": {"type": "string", "format": "date", "description": "Date the change takes effect"},
                },
            },
        },
    },
    "open_new_account": {
        "name": "open_new_account",
        "url": "http://localhost:8203",
        "version": "1.0.0",
        "description": "Opens a new checking or savings account",
        "capabilities": {},
        "skills": [],
        "extensions": {
            "display_name": "Open New Account",
            "risk_level": "high",
            "input_schema": {
                "type": "object",
                "required": ["customer_id", "account_type", "initial_deposit"],
                "properties": {
                    "customer_id": {"type": "string"},
                    "account_type": {"type": "string", "enum": ["checking", "savings"]},
                    "initial_deposit": {"type": "number", "minimum": 25},
                    "currency": {"type": "string", "default": "USD"},
                },
            },
        },
    },
}


# --- Layer 1: _make_agent_tool ---


def test_make_agent_tool_signature():
    """Tool function has correct parameters from schema."""
    tool = _make_agent_tool(
        name="address_change",
        description="Updates address",
        risk_level="low",
        agent_url="http://localhost:8201",
        properties={
            "street": {"type": "string", "description": "Street"},
            "city": {"type": "string", "description": "City"},
        },
        required=["street", "city"],
    )
    sig = inspect.signature(tool)
    params = list(sig.parameters.keys())
    assert "customer_id" in params
    assert "street" in params
    assert "city" in params


def test_make_agent_tool_optional_params():
    """Optional parameters get default values."""
    tool = _make_agent_tool(
        name="test_agent",
        description="Test",
        risk_level="low",
        agent_url="http://localhost:9999",
        properties={
            "required_field": {"type": "string"},
            "optional_field": {"type": "string", "default": "default_val"},
        },
        required=["required_field"],
    )
    sig = inspect.signature(tool)
    assert sig.parameters["optional_field"].default == "default_val"
    assert sig.parameters["required_field"].default is inspect.Parameter.empty


def test_make_agent_tool_number_type():
    """Number and boolean fields get proper Python annotations."""
    tool = _make_agent_tool(
        name="test_agent",
        description="Test",
        risk_level="low",
        agent_url="http://localhost:9999",
        properties={
            "amount": {"type": "number"},
            "confirmed": {"type": "boolean"},
        },
        required=["amount"],
    )
    sig = inspect.signature(tool)
    assert sig.parameters["amount"].annotation is float
    assert sig.parameters["confirmed"].annotation is bool
    assert sig.parameters["confirmed"].default is False


def test_make_agent_tool_high_risk_docstring():
    """High-risk tools include a warning in the docstring."""
    tool = _make_agent_tool(
        name="close_account",
        description="Closes account",
        risk_level="high",
        agent_url="http://localhost:8204",
        properties={"account_id": {"type": "string"}},
        required=["account_id"],
    )
    assert "HIGH-RISK" in tool.__doc__


def test_make_agent_tool_low_risk_no_warning():
    """Low-risk tools do not include the high-risk warning."""
    tool = _make_agent_tool(
        name="address_change",
        description="Updates address",
        risk_level="low",
        agent_url="http://localhost:8201",
        properties={"street": {"type": "string"}},
        required=["street"],
    )
    assert "HIGH-RISK" not in tool.__doc__


def test_make_agent_tool_name():
    """Tool function has the correct name."""
    tool = _make_agent_tool(
        name="my_tool",
        description="My tool",
        risk_level="low",
        agent_url="http://localhost:9999",
        properties={},
        required=[],
    )
    assert tool.__name__ == "my_tool"
    assert tool.__qualname__ == "my_tool"


# --- Layer 2: build_agent_tools ---


def test_build_agent_tools_count():
    """One tool per discovered agent."""
    discovery = AgentDiscovery()
    discovery._agents = SAMPLE_AGENTS
    tools = build_agent_tools(discovery)
    assert len(tools) == 2


def test_build_agent_tools_names():
    """Tools are named after agents."""
    discovery = AgentDiscovery()
    discovery._agents = SAMPLE_AGENTS
    tools = build_agent_tools(discovery)
    names = {t.__name__ for t in tools}
    assert "address_change" in names
    assert "open_new_account" in names


def test_build_agent_tools_excludes_customer_id():
    """customer_id is not in tool parameters (except the first one we add)."""
    discovery = AgentDiscovery()
    discovery._agents = SAMPLE_AGENTS
    tools = build_agent_tools(discovery)
    addr_tool = next(t for t in tools if t.__name__ == "address_change")
    sig = inspect.signature(addr_tool)
    # customer_id should be present (we add it explicitly)
    assert "customer_id" in sig.parameters
    # But schema fields like street, city should also be present
    assert "street" in sig.parameters
    assert "city" in sig.parameters


# --- Layer 3: _instruction ---


def test_instruction_includes_customer_id():
    discovery = AgentDiscovery()
    discovery._agents = SAMPLE_AGENTS
    agent_mod._discovery = discovery

    ctx = MagicMock()
    ctx.state = {"customer_id": "CUST001"}
    prompt = _instruction(ctx)

    assert "CUST001" in prompt
    assert "customer_id" in prompt


def test_instruction_high_risk_warning():
    discovery = AgentDiscovery()
    discovery._agents = SAMPLE_AGENTS
    agent_mod._discovery = discovery

    ctx = MagicMock()
    ctx.state = {}
    prompt = _instruction(ctx)

    assert "HIGH-RISK" in prompt
    assert "open_new_account" in prompt


def test_instruction_no_state():
    """Handles missing state gracefully."""
    discovery = AgentDiscovery()
    discovery._agents = SAMPLE_AGENTS
    agent_mod._discovery = discovery

    prompt = _instruction(None)
    assert "unknown" in prompt


# --- Layer 4: _send_a2a ---


def test_send_a2a_success():
    """_send_a2a returns data from artifact DataPart."""
    mock_response = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "status": {"state": "completed"},
            "artifacts": [
                {
                    "parts": [
                        {"kind": "data", "data": {"status": "completed", "id": "123"}}
                    ]
                }
            ],
        },
    }

    with patch("agents.command.agent.httpx.Client") as MockClient:
        mock_client = MagicMock()
        MockClient.return_value.__enter__ = MagicMock(return_value=mock_client)
        MockClient.return_value.__exit__ = MagicMock(return_value=False)
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_response
        mock_client.post.return_value = mock_resp

        result = _send_a2a("http://localhost:8201", {"customer_id": "c1"})
        assert result == {"status": "completed", "id": "123"}


def test_send_a2a_failed_status():
    """_send_a2a returns error when remote agent fails."""
    mock_response = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "status": {"state": "failed"},
            "artifacts": [],
        },
    }

    with patch("agents.command.agent.httpx.Client") as MockClient:
        mock_client = MagicMock()
        MockClient.return_value.__enter__ = MagicMock(return_value=mock_client)
        MockClient.return_value.__exit__ = MagicMock(return_value=False)
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_response
        mock_client.post.return_value = mock_resp

        result = _send_a2a("http://localhost:8201", {"customer_id": "c1"})
        assert result["status"] == "error"


def test_send_a2a_no_artifacts():
    """_send_a2a returns completed when no artifacts."""
    mock_response = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "status": {"state": "completed"},
        },
    }

    with patch("agents.command.agent.httpx.Client") as MockClient:
        mock_client = MagicMock()
        MockClient.return_value.__enter__ = MagicMock(return_value=mock_client)
        MockClient.return_value.__exit__ = MagicMock(return_value=False)
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_response
        mock_client.post.return_value = mock_resp

        result = _send_a2a("http://localhost:8201", {})
        assert result["status"] == "completed"


# --- Layer 5: root_agent + callback ---


def test_root_agent_is_llm_agent():
    from google.adk.agents import LlmAgent

    assert isinstance(root_agent, LlmAgent)
    assert root_agent.name == "command_agent"


def test_root_agent_starts_with_no_tools():
    assert root_agent.tools == []


def test_before_agent_callback_populates_tools():
    """Callback sets tools from discovery on root_agent."""
    discovery = AgentDiscovery()
    discovery._agents = SAMPLE_AGENTS
    agent_mod._discovery = discovery
    old_tools = agent_mod.root_agent.tools

    ctx = MagicMock()
    result = _before_agent_callback(callback_context=ctx)

    assert result is None
    assert len(agent_mod.root_agent.tools) == 2
    names = {t.__name__ for t in agent_mod.root_agent.tools}
    assert "address_change" in names
    assert "open_new_account" in names

    agent_mod.root_agent.tools = old_tools


def test_before_agent_callback_no_discovery():
    """Callback is a no-op when discovery is not set."""
    old = agent_mod._discovery
    agent_mod._discovery = None
    old_tools = list(agent_mod.root_agent.tools)

    ctx = MagicMock()
    result = _before_agent_callback(callback_context=ctx)

    assert result is None
    assert agent_mod.root_agent.tools == old_tools

    agent_mod._discovery = old


# --- Layer 6: Storage tests ---


def test_update_workflow_type():
    storage = Storage()
    req = storage.create_request(customer_id="c1", original_text="test")
    assert req.workflow_type is None
    updated = storage.update_workflow_type(req.request_id, "address_change")
    assert updated.workflow_type == "address_change"


def test_merge_extracted_data():
    storage = Storage()
    req = storage.create_request(customer_id="c1", original_text="test")
    storage.update_extracted_data(req.request_id, {"street": "123 Main", "city": "NY"})
    merged = storage.merge_extracted_data(req.request_id, {"state": "NY", "city": "LA"})
    assert merged.extracted_data == {"street": "123 Main", "city": "LA", "state": "NY"}


# --- Layer 7: Server endpoint tests ---


async def test_health_endpoint():
    from httpx import ASGITransport, AsyncClient

    from agents.command.server import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


# --- Layer 8: CommandAgentExecutor tests ---


class FakeEventQueue:
    """Collects events for assertions."""

    def __init__(self):
        self.events = []

    async def enqueue_event(self, event):
        self.events.append(event)


class FakeRequestContext:
    """Minimal RequestContext stub for executor tests."""

    def __init__(self, payload: dict, task_id="test-task", context_id="test-ctx"):
        self.task_id = task_id
        self.context_id = context_id
        self._params = MagicMock()
        # Simulate DataPart with payload
        part = MagicMock()
        part.root = MagicMock()
        part.root.data = payload
        self._params.message.parts = [part]


@pytest.mark.asyncio
async def test_executor_form_submission():
    """CommandAgentExecutor routes form submissions directly to execution agent."""
    from agents.command.a2a_executor import CommandAgentExecutor

    runner = MagicMock()
    session_service = MagicMock()
    executor = CommandAgentExecutor(runner=runner, session_service=session_service)

    context = FakeRequestContext({
        "customer_id": "C-1001",
        "input_mode": "form",
        "workflow_type": "address_change",
        "form_data": {"street": "123 Main St", "city": "NY"},
    })
    queue = FakeEventQueue()

    # Mock discovery and send_a2a_direct
    mock_discovery = MagicMock()
    mock_discovery.agents = {
        "address_change": {"url": "http://localhost:8201", "extensions": {}},
    }

    with patch("agents.command.a2a_executor.get_discovery", return_value=mock_discovery), \
         patch("agents.command.a2a_executor.send_a2a_direct", return_value={"status": "completed", "message": "Address updated"}):
        await executor.execute(context, queue)

    # Should have artifact + status events
    from a2a.helpers import proto_helpers as ph
    from a2a.types import TaskState

    assert len(queue.events) == 2
    artifact_event = queue.events[0]
    status_event = queue.events[1]

    data_parts = ph.get_data_parts(artifact_event.artifact.parts)
    result_data = data_parts[0]
    assert result_data["response"] == "Address updated"
    assert result_data["status"] == "completed"

    assert status_event.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.asyncio
async def test_executor_form_unknown_workflow():
    """CommandAgentExecutor returns error for unknown workflow type."""
    from a2a.helpers import proto_helpers as ph

    from agents.command.a2a_executor import CommandAgentExecutor

    runner = MagicMock()
    session_service = MagicMock()
    executor = CommandAgentExecutor(runner=runner, session_service=session_service)

    context = FakeRequestContext({
        "customer_id": "C-1001",
        "input_mode": "form",
        "workflow_type": "nonexistent",
        "form_data": {"key": "value"},
    })
    queue = FakeEventQueue()

    mock_discovery = MagicMock()
    mock_discovery.agents = {}

    with patch("agents.command.a2a_executor.get_discovery", return_value=mock_discovery):
        await executor.execute(context, queue)

    data_parts = ph.get_data_parts(queue.events[0].artifact.parts)
    result_data = data_parts[0]
    assert result_data["status"] == "failed"
    assert "nonexistent" in result_data["response"]
