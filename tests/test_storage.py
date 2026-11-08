"""Tests for SQLite storage layer."""

from agents.common.models import RequestStatus
from agents.common.storage import Storage


def test_create_request():
    store = Storage()
    req = store.create_request("C1", "change my address")
    assert req.customer_id == "C1"
    assert req.original_text == "change my address"
    assert req.status == RequestStatus.submitted
    assert req.request_id


def test_get_request_found():
    store = Storage()
    created = store.create_request("C1", "help")
    fetched = store.get_request(created.request_id)
    assert fetched is not None
    assert fetched.request_id == created.request_id
    assert fetched.customer_id == "C1"


def test_get_request_not_found():
    store = Storage()
    assert store.get_request("nonexistent") is None


def test_list_requests_empty():
    store = Storage()
    assert store.list_requests("C1") == []


def test_list_requests_multiple():
    store = Storage()
    store.create_request("C1", "req1")
    store.create_request("C1", "req2")
    store.create_request("C2", "other")
    results = store.list_requests("C1")
    assert len(results) == 2
    assert all(r.customer_id == "C1" for r in results)


def test_update_status():
    store = Storage()
    req = store.create_request("C1", "help")
    updated = store.update_status(req.request_id, RequestStatus.in_progress)
    assert updated.status == RequestStatus.in_progress
    assert updated.updated_at >= req.updated_at


def test_update_extracted_data():
    store = Storage()
    req = store.create_request("C1", "help")
    data = {"street": "123 New St", "city": "Town"}
    updated = store.update_extracted_data(req.request_id, data)
    assert updated.extracted_data == data


def test_update_result():
    store = Storage()
    req = store.create_request("C1", "help")
    result = {"success": True, "message": "Done"}
    updated = store.update_result(req.request_id, result)
    assert updated.result == result


def test_add_conversation_message():
    store = Storage()
    req = store.create_request("C1", "help")
    updated = store.add_message(req.request_id, "customer", "I need help")
    assert len(updated.conversation) == 1
    assert updated.conversation[0].role == "customer"
    assert updated.conversation[0].message == "I need help"

    updated2 = store.add_message(req.request_id, "agent", "How can I help?")
    assert len(updated2.conversation) == 2
    assert updated2.conversation[1].role == "agent"


def test_multiple_requests_same_customer():
    store = Storage()
    r1 = store.create_request("C1", "first")
    r2 = store.create_request("C1", "second")
    assert r1.request_id != r2.request_id
    all_reqs = store.list_requests("C1")
    assert len(all_reqs) == 2
