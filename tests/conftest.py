"""Shared test fixtures and helpers for A2A v1.0 agent tests."""

import uuid

import httpx

A2A_HEADERS = {"A2A-Version": "1.0"}


def a2a_request(payload: dict) -> dict:
    """Build an A2A v1.0 SendMessage JSON-RPC request."""
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [{"data": payload}],
            }
        },
    }


def extract_result(body: dict) -> dict:
    """Extract the structured artifact dict from an A2A v1.0 (or v0.3) JSON-RPC response."""
    raw = body.get("result", {})
    task_obj = raw.get("task") if isinstance(raw.get("task"), dict) else raw
    artifacts = task_obj.get("artifacts", [])
    if artifacts:
        parts = artifacts[0].get("parts", [])
        if parts:
            return parts[0].get("data", {})
    return {}


def make_a2a_client(app) -> httpx.AsyncClient:
    """Create an async test client pre-configured with A2A-Version: 1.0 headers."""
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers=A2A_HEADERS,
    )
