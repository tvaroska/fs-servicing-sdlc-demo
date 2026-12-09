"""Regression tests for regenerative contract invariants (AC-1, AC-4, AC-17, CR-2)."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bank.common.approval import issue_approval_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import load_agent_keys
from scripts.register_agents import build_signed_baseline_manifest
from tests.conftest import (
    asgi_client,
    customer_headers,
    running_servicing_stack,
    service_headers,
)
from tests.contracts.test_card_vendor_contract import (
    build_python_signed_vendor_card,
    create_recorded_card_vendor_app,
)


@pytest.mark.asyncio
async def test_ac1_concurrent_outbox_flush_preserves_1to1_receipts(tmp_path: Path) -> None:
    """AC-1 / LEDGER-01: Concurrent Core mutations emit each receipt_id exactly once in Records."""
    async with running_servicing_stack(tmp_path, with_gateway=False) as stack:
        john_hdr = customer_headers("CUST001")
        today = date.today()

        async def _place_hold(idx: int) -> None:
            conv_id = (
                await stack.channel_client.post("/conversations", headers=john_hdr)
            ).json()["conversation_id"]
            resp = await stack.channel_client.post(
                f"/conversations/{conv_id}/messages",
                headers=john_hdr,
                json={
                    "mode": "form",
                    "skill": "mail_hold",
                    "form_data": {
                        "start_date": (today + timedelta(days=5 + idx)).isoformat(),
                        "end_date": (today + timedelta(days=10 + idx)).isoformat(),
                    },
                },
            )
            assert resp.status_code == 200

        await asyncio.gather(*[_place_hold(i) for i in range(8)])

        agent_keys = load_agent_keys()
        cr = await stack.core_client.get(
            "/reconciliation/receipts",
            headers={HEADER_AGENT_KEY: str(agent_keys["auditor"]["key"])},
        )
        assert cr.status_code == 200
        core_ids = [str(r["receipt_id"]) for r in cr.json()["receipts"]]
        assert len(core_ids) == 8

        events = await stack.records_store.backend.select_rows("events")
        counts = Counter(
            str((ev.get("data") or {}).get("receipt_id") or "")
            for ev in events
            if ev.get("type") == "receipt"
        )
        assert all(counts[rid] == 1 for rid in core_ids)


@pytest.mark.asyncio
async def test_ac17_self_transfer_refused_and_preserves_balance(tmp_path: Path) -> None:
    """AC-17 / LEDGER-02: Transferring an account to itself returns 400 and never mints money."""
    async with running_servicing_stack(tmp_path, with_gateway=False) as stack:
        bob_hdr = customer_headers("CUST003")
        agent_keys = load_agent_keys()
        before = (
            await stack.core_client.get(
                "/customers/CUST003/facts",
                headers={
                    HEADER_AGENT_KEY: str(agent_keys["close_account"]["key"]),
                    HEADER_IDENTITY: bob_hdr[HEADER_IDENTITY],
                },
            )
        ).json()
        bal_before = Decimal(str(before["balances"]["ACC-3002"]))

        tok = issue_approval_token(
            aud="close_account",
            sub="CUST003",
            act="close_account",
            values={
                "account_id": "ACC-3002",
                "payout_account_id": "ACC-3002",
                "amount": "100.00",
                "reason": "voluntary",
            },
            steps=[
                {"type": "consent", "at": "2026-03-15T12:00:00Z"},
                {"type": "otp", "at": "2026-03-15T12:00:01Z"},
                {
                    "type": "staff",
                    "at": "2026-03-15T12:00:02Z",
                    "by": "priya",
                    "callback": "reached",
                },
            ],
            policy_hash="sha256:test",
            request_id="req_ac17_test",
        )
        resp = await stack.core_client.post(
            "/accounts/ACC-3002/transfer",
            headers={
                HEADER_AGENT_KEY: str(agent_keys["close_account"]["key"]),
                HEADER_IDENTITY: bob_hdr[HEADER_IDENTITY],
                HEADER_APPROVAL: tok,
                HEADER_IDEMPOTENCY_STEP: "transfer",
                HEADER_REQUEST_ID: "req_ac17_test",
            },
            json={"to_account_id": "ACC-3002", "amount": "100.00", "reason": "voluntary"},
        )
        assert resp.status_code == 400

        after = (
            await stack.core_client.get(
                "/customers/CUST003/facts",
                headers={
                    HEADER_AGENT_KEY: str(agent_keys["close_account"]["key"]),
                    HEADER_IDENTITY: bob_hdr[HEADER_IDENTITY],
                },
            )
        ).json()
        assert Decimal(str(after["balances"]["ACC-3002"])) == bal_before


@pytest.mark.asyncio
async def test_ac4_consent_without_values_hash_rejected_fail_closed(tmp_path: Path) -> None:
    """AC-4 / LEDGER-03: POST /consent omitting values_hash fails closed with HTTP 400."""
    async with running_servicing_stack(tmp_path, with_gateway=False) as stack:
        bob_hdr = customer_headers("CUST003")
        conv_id = (
            await stack.channel_client.post("/conversations", headers=bob_hdr)
        ).json()["conversation_id"]
        opened = (
            await stack.channel_client.post(
                f"/conversations/{conv_id}/messages",
                headers=bob_hdr,
                json={
                    "mode": "form",
                    "skill": "open_account",
                    "form_data": {
                        "account_type": "savings",
                        "initial_deposit": "150.00",
                        "funding_account": "checking ending 3001",
                    },
                },
            )
        ).json()
        appr_id = opened["approval_card"]["approval_id"]

        bad = await stack.channel_client.post(
            f"/conversations/{conv_id}/consent",
            headers=bob_hdr,
            json={"approval_id": appr_id, "decision": "approve"},
        )
        assert bad.status_code == 400


@pytest.mark.asyncio
async def test_cr2_replace_card_prepare_strips_pii_and_sources_address_from_core(
    tmp_path: Path,
) -> None:
    """CR-2 / EGRESS-01..02: replace_card prepare sends zero personal data and ignores user PII."""
    vendor_app, _, vendor_calls = create_recorded_card_vendor_app(version="2.0.0")
    async with (
        asgi_client(vendor_app, "http://card-vendor") as vendor_client,
        running_servicing_stack(
            tmp_path,
            apply_baseline=False,
            vendor_clients={"card_services": vendor_client},
            with_gateway=False,
        ) as stack,
    ):
        v2_card = build_python_signed_vendor_card("2")
        baseline = build_signed_baseline_manifest(vendor_card=v2_card)
        assert (
            await stack.control_plane_client.post(
                "/catalog/baseline", headers=service_headers("registrar"), json=baseline
            )
        ).status_code == 200
        # Narrow v2 scopes via control-plane store for test setup
        await stack.control_plane_store.backend.update_rows(
            "catalog",
            where={"name": "card_services"},
            values={
                "status": "approved",
                "approved_scopes": {
                    "freeze_card": ["card_token"],
                    "replace_card": ["card_token", "mailing_address"],
                },
            },
        )

        john_hdr = customer_headers("CUST001")
        conv_id = (
            await stack.channel_client.post("/conversations", headers=john_hdr)
        ).json()["conversation_id"]
        resp = await stack.channel_client.post(
            f"/conversations/{conv_id}/messages",
            headers=john_hdr,
            json={
                "mode": "form",
                "skill": "replace_card",
                "form_data": {
                    "card_token": "credit card ending 4821",
                    "mailing_address": "SSN 123-45-6789 mother Bouvier",
                },
            },
        )
        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        assert len(vendor_calls) == 1
        assert vendor_calls[0]["mode"] == "prepare"
        assert "mailing_address" not in (vendor_calls[0].get("values") or {})
        card_vals = (body.get("approval_card") or {}).get("values") or {}
        assert "123-45-6789" not in str(card_vals.get("mailing_address", ""))
        assert "Springfield" in str(card_vals.get("mailing_address", ""))
