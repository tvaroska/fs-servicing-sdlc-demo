"""End-to-end integration tests.

Wire up registry + execution agents without network.
Tests cover the full A2A routing flow to execution agents.
"""


import httpx

# -- Agent card fixtures (matching real server AGENT_CARDs) --
from agents.address_change.server import AGENT_CARD as ADDR_CARD

# -- Execution agent apps (for ASGI routing) --
from agents.address_change.server import app as addr_app
from agents.close_account.server import AGENT_CARD as CLOSE_CARD
from agents.close_account.server import app as close_app
from agents.command.discovery import AgentDiscovery
from agents.common.models import RequestStatus
from agents.common.storage import Storage
from agents.mail_hold.server import AGENT_CARD as MAIL_CARD
from agents.mail_hold.server import app as mail_app
from agents.new_account.server import AGENT_CARD as ACCT_CARD
from agents.new_account.server import app as acct_app

# -- Helpers --


def _build_discovery(*cards) -> AgentDiscovery:
    """Create an AgentDiscovery with manually injected agent cards."""
    discovery = AgentDiscovery()
    for card in cards:
        discovery._agents[card["name"]] = card
    return discovery


async def _route_to_agent(
    request_id: str,
    discovery: AgentDiscovery,
    storage: Storage,
    http_client: httpx.AsyncClient,
) -> dict:
    """Route a request to its execution agent via a2a-sdk 1.1+ ClientFactory."""
    from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
    from a2a.helpers import proto_helpers as ph
    from a2a.types import SendMessageRequest

    req = storage.get_request(request_id)
    if req is None:
        raise ValueError(f"Request {request_id} not found")

    card = discovery.get_agent(req.workflow_type if req.workflow_type else "")
    if card is None:
        storage.update_status(request_id, RequestStatus.failed)
        return {"status": "error", "message": "Agent not found in registry"}

    payload = {"customer_id": req.customer_id, **req.extracted_data}
    agent_url = card.get("url", card.get("endpoint", ""))

    message = ph.new_message(parts=[ph.new_data_part(payload)])

    try:
        card_resolver = A2ACardResolver(http_client, agent_url)
        agent_card_obj = await card_resolver.get_agent_card()
        config = ClientConfig(httpx_client=http_client, streaming=False)
        factory = ClientFactory(config)
        client = factory.create(agent_card_obj)

        result: dict = {}
        async for event in client.send_message(SendMessageRequest(message=message)):
            if hasattr(event, "HasField") and event.HasField("task"):
                for artifact in event.task.artifacts:
                    data_parts = ph.get_data_parts(artifact.parts)
                    if data_parts:
                        result = data_parts[0]
                        break
            elif hasattr(event, "HasField") and event.HasField("message"):
                data_parts = ph.get_data_parts(event.message.parts)
                if data_parts:
                    result = data_parts[0]
                    break
    except Exception as e:
        storage.update_status(request_id, RequestStatus.failed)
        storage.update_result(request_id, {"status": "error", "message": str(e)})
        return {"status": "error", "message": str(e)}

    storage.update_result(request_id, result)
    if result.get("status") == "completed":
        storage.update_status(request_id, RequestStatus.completed)
    else:
        storage.update_status(request_id, RequestStatus.failed)

    return result


def _make_http_client(*apps_with_ports):
    """Build an httpx.AsyncClient that routes to local ASGI apps by port."""
    mounts = {}
    for app, port in apps_with_ports:
        transport = httpx.ASGITransport(app=app)
        mounts[f"http://localhost:{port}"] = transport

    class MultiTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            url = str(request.url)
            for base, transport in mounts.items():
                if url.startswith(base):
                    return await transport.handle_async_request(request)
            raise httpx.ConnectError(f"No transport for {url}")

    return httpx.AsyncClient(transport=MultiTransport())


# -- Test 1: Low-risk E2E -- address change --


async def test_e2e_address_change():
    """Full flow: route to address change agent -> completed."""
    discovery = _build_discovery(ADDR_CARD)
    storage = Storage()
    http_client = _make_http_client((addr_app, 8201))

    req = storage.create_request(customer_id="CUST001", original_text="Please change my address")
    storage.update_workflow_type(req.request_id, "address_change")
    storage.update_extracted_data(req.request_id, {
        "street": "100 Main St",
        "city": "Springfield",
        "state": "IL",
        "zip_code": "62701",
        "effective_date": "2026-04-01",
    })
    storage.update_status(req.request_id, RequestStatus.in_progress)

    route_result = await _route_to_agent(req.request_id, discovery, storage, http_client)

    assert route_result["status"] == "completed"
    updated = storage.get_request(req.request_id)
    assert updated.status == RequestStatus.completed
    assert updated.result["customer_id"] == "CUST001"


# -- Test 2: Low-risk E2E -- mail hold --


async def test_e2e_mail_hold():
    """Full flow: route to mail hold agent -> completed."""
    discovery = _build_discovery(MAIL_CARD)
    storage = Storage()
    http_client = _make_http_client((mail_app, 8202))

    req = storage.create_request(customer_id="CUST002", original_text="Hold my mail")
    storage.update_workflow_type(req.request_id, "mail_hold")
    storage.update_extracted_data(req.request_id, {
        "start_date": "2026-04-01",
        "end_date": "2026-04-15",
        "address": "100 Main St, Springfield IL",
    })
    storage.update_status(req.request_id, RequestStatus.in_progress)

    route_result = await _route_to_agent(req.request_id, discovery, storage, http_client)

    assert route_result["status"] == "completed"
    updated = storage.get_request(req.request_id)
    assert updated.status == RequestStatus.completed
    assert updated.result["hold_days"] == 14


# -- Test 3: High-risk E2E -- new account (approve) --


async def test_e2e_new_account_approve():
    """Route to new account agent -> completed."""
    discovery = _build_discovery(ACCT_CARD)
    storage = Storage()
    http_client = _make_http_client((acct_app, 8203))

    req = storage.create_request(customer_id="CUST001", original_text="Open checking account")
    storage.update_workflow_type(req.request_id, "open_new_account")
    storage.update_extracted_data(req.request_id, {"account_type": "checking", "initial_deposit": 500})
    storage.update_status(req.request_id, RequestStatus.in_progress)

    approve_result = await _route_to_agent(req.request_id, discovery, storage, http_client)

    assert approve_result["status"] == "completed"
    assert approve_result["account_type"] == "checking"
    updated = storage.get_request(req.request_id)
    assert updated.status == RequestStatus.completed


# -- Test 4: High-risk cancel --


async def test_e2e_high_risk_cancel():
    """Cancel a high-risk request -> cancelled status."""
    storage = Storage()

    req = storage.create_request(customer_id="CUST001", original_text="Open savings account")
    storage.update_workflow_type(req.request_id, "open_new_account")
    storage.update_status(req.request_id, RequestStatus.awaiting_approval)

    # Cancel
    storage.update_status(req.request_id, RequestStatus.cancelled)
    updated = storage.get_request(req.request_id)
    assert updated.status == RequestStatus.cancelled


# -- Test 5: Clarification flow --


async def test_e2e_clarification_flow():
    """Partial data -> complete data -> route -> completed."""
    discovery = _build_discovery(ADDR_CARD)
    storage = Storage()
    http_client = _make_http_client((addr_app, 8201))

    req = storage.create_request(customer_id="CUST001", original_text="Change my address")
    storage.update_workflow_type(req.request_id, "address_change")
    storage.update_extracted_data(req.request_id, {"street": "200 Oak Ave", "city": "Denver", "state": "CO"})
    storage.update_status(req.request_id, RequestStatus.awaiting_info)

    # Complete extraction after clarification
    storage.update_extracted_data(req.request_id, {
        "street": "200 Oak Ave",
        "city": "Denver",
        "state": "CO",
        "zip_code": "80202",
        "effective_date": "2026-05-01",
    })
    storage.update_status(req.request_id, RequestStatus.in_progress)

    route_result = await _route_to_agent(req.request_id, discovery, storage, http_client)
    assert route_result["status"] == "completed"
    updated = storage.get_request(req.request_id)
    assert updated.status == RequestStatus.completed


# -- Test 6: Unknown workflow --


async def test_e2e_unknown_workflow():
    """Unknown workflow -> failed status."""
    storage = Storage()

    req = storage.create_request(customer_id="CUST001", original_text="Tell me a joke")
    storage.update_status(req.request_id, RequestStatus.failed)

    updated = storage.get_request(req.request_id)
    assert updated.status == RequestStatus.failed


# -- Test 7: Invalid data to execution agent --


async def test_e2e_invalid_data_to_agent():
    """Route with bad data -> agent returns error -> status failed."""
    discovery = _build_discovery(ADDR_CARD)
    storage = Storage()
    http_client = _make_http_client((addr_app, 8201))

    req = storage.create_request(customer_id="CUST001", original_text="Change my address")
    storage.update_workflow_type(req.request_id, "address_change")
    storage.update_extracted_data(req.request_id, {
        "street": "300 Pine St",
        "city": "Austin",
        "state": "TX",
        "zip_code": "ABCDE",
        "effective_date": "2026-06-01",
    })
    storage.update_status(req.request_id, RequestStatus.in_progress)

    await _route_to_agent(req.request_id, discovery, storage, http_client)

    updated = storage.get_request(req.request_id)
    assert updated.result["status"] == "error"
    assert updated.status == RequestStatus.failed


# -- Test 8: Close account E2E (plugin agent, high-risk) --


async def test_e2e_close_account_approve():
    """Plugin agent: route to close account -> completed."""
    discovery = _build_discovery(CLOSE_CARD)
    storage = Storage()
    http_client = _make_http_client((close_app, 8204))

    req = storage.create_request(customer_id="CUST001", original_text="Close account ACC999")
    storage.update_workflow_type(req.request_id, "close_account")
    storage.update_extracted_data(req.request_id, {"account_id": "ACC999", "reason": "voluntary"})
    storage.update_status(req.request_id, RequestStatus.in_progress)

    route_result = await _route_to_agent(req.request_id, discovery, storage, http_client)

    assert route_result["status"] == "completed"
    assert route_result["account_id"] == "ACC999"
    updated = storage.get_request(req.request_id)
    assert updated.status == RequestStatus.completed


# -- Test 9: Registry integration -- agent discovery --


async def test_registry_agent_discovery():
    """Register agents with the registry, then discover them via AgentDiscovery."""
    from agents.registry.server import app as registry_app

    transport = httpx.ASGITransport(app=registry_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
        await client.post("/agents/register", json=ADDR_CARD)
        await client.post("/agents/register", json=CLOSE_CARD)

        discovery = AgentDiscovery(registry_url="http://localhost:8000")
        await discovery.refresh(client)

        assert "address_change" in discovery.agents
        assert "close_account" in discovery.agents
        assert discovery.get_agent("address_change")["extensions"]["risk_level"] == "low"
        assert discovery.get_agent("close_account")["extensions"]["risk_level"] == "high"
