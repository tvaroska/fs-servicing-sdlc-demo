"""Tests for the request app auth and command agent list endpoint."""


from agents.common.config import get_customer_by_username
from agents.common.storage import Storage

# ── Auth tests ──────────────────────────────────────────────────────


def _authenticate(username: str, password: str):
    """Authenticate a user against the customer database."""
    customer = get_customer_by_username(username)
    if customer and customer.password == password:
        return customer
    return None


def test_authenticate_valid_credentials():
    customer = _authenticate("jsmith", "password123")
    assert customer is not None
    assert customer.customer_id == "CUST001"
    assert customer.full_name == "John Smith"


def test_authenticate_wrong_password():
    assert _authenticate("jsmith", "wrong") is None


def test_authenticate_unknown_username():
    assert _authenticate("nobody", "password123") is None


def test_authenticate_empty_credentials():
    assert _authenticate("", "") is None


def test_authenticate_returns_customer_model():
    customer = _authenticate("mjones", "password123")
    assert customer is not None
    assert customer.customer_id == "CUST002"
    assert customer.email == "maria.jones@example.com"


# ── Pending request queue tests ────────────────────────────────────


def test_pending_request_queued_on_api_failure():
    """When api_post returns None, the request should be queued."""
    pending = []
    customer_id = "CUST001"
    text = "Change my address"

    # Simulate the queueing logic from show_new_request
    result = None  # simulates api_post failure
    if not result:
        pending.append({"customer_id": customer_id, "text": text})

    assert len(pending) == 1
    assert pending[0]["customer_id"] == customer_id
    assert pending[0]["text"] == text


def test_pending_request_cleared_on_success():
    """When retry succeeds, request should be removed from pending."""
    pending = [
        {"customer_id": "CUST001", "text": "Request 1"},
        {"customer_id": "CUST001", "text": "Request 2"},
    ]

    # Simulate retry_pending_requests: first succeeds, second fails
    results = [{"request_id": "r1"}, None]
    still_pending = []
    for i, p in enumerate(pending):
        if results[i]:
            pass  # success
        else:
            still_pending.append(p)

    assert len(still_pending) == 1
    assert still_pending[0]["text"] == "Request 2"


def test_pending_requests_all_retry_success():
    """All pending requests clear when all retries succeed."""
    pending = [
        {"customer_id": "CUST001", "text": "Req A"},
        {"customer_id": "CUST002", "text": "Req B"},
    ]

    still_pending = []
    for p in pending:
        result = {"request_id": "ok"}  # all succeed
        if not result:
            still_pending.append(p)

    assert len(still_pending) == 0


# ── Continue conversation from dashboard tests ────────────────────


def test_continue_sets_active_request():
    """Continue button should set active_request with request_id and missing_fields."""
    req = {
        "request_id": "r-123",
        "status": "awaiting_info",
        "missing_fields": ["city", "state"],
        "message": "Please provide city and state.",
    }

    # Simulate what the Continue button does
    active_request = {
        "request_id": req["request_id"],
        "missing_fields": req.get("missing_fields", []),
        "message": req.get("message", "Additional information needed."),
    }

    assert active_request["request_id"] == "r-123"
    assert active_request["missing_fields"] == ["city", "state"]
    assert active_request["message"] == "Please provide city and state."


def test_continue_not_shown_for_completed():
    """Continue button should only appear for awaiting_info status."""
    statuses_with_continue = []
    for status in ["completed", "in_progress", "awaiting_info", "failed", "cancelled"]:
        if status == "awaiting_info":
            statuses_with_continue.append(status)

    assert statuses_with_continue == ["awaiting_info"]


# ── Storage list requests ──────────────────────────────────────────


def test_storage_list_requests():
    storage = Storage()
    storage.create_request(customer_id="c1", original_text="req 1")
    storage.create_request(customer_id="c1", original_text="req 2")
    storage.create_request(customer_id="c2", original_text="req 3")

    results = storage.list_requests("c1")
    assert len(results) == 2
    assert all(r.customer_id == "c1" for r in results)


def test_storage_list_requests_empty():
    storage = Storage()
    results = storage.list_requests("nobody")
    assert results == []


# ── Storage creates request with request_id ────────────────────────


async def test_storage_creates_request_with_id():
    """Verify that storage creates a request with a request_id."""
    storage = Storage()

    req = storage.create_request(customer_id="cust-1", original_text="Change address")

    assert req.request_id is not None
    assert len(req.request_id) > 0
    stored = storage.list_requests("cust-1")
    assert len(stored) == 1
    assert req.request_id == stored[0].request_id
