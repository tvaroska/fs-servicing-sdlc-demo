#!/usr/bin/env python3
"""End-to-end verification against a live Docker Compose stack (Build Plan §7, §8.3).

Exercises:
1. Deploy-time registration & Dana/COO approval of internal specialists + live TS `card-vendor`.
2. UC1 Card Freeze via Form (`0` model calls) through Egress Guard to TypeScript `card-vendor`.
3. UC1 Card Freeze via Chat (`1` model call) through real LiteLLM `model-gateway`
   (`ScriptedCustomLLM` + `RecordsLoggerCallback`) and Egress Guard to TypeScript `card-vendor`.
4. Trust Scene A Two-Step Bypass:
   - Step 1 (optional `--docker-exec` when invoked on the Docker host): `mail-hold` cannot reach
     `control-plane:8000` or `card-vendor:8401`, and `card-vendor` cannot reach `core:8020`.
   - Step 2: Direct call to `core:8020` with a valid agent key and customer identity token but
     without an approval JWS token is refused (`403`) and recorded as `blocked_attempt`.
5. Daily anchor write (`POST /anchor`) and `auditor_check` cross-log & reconciliation gate.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import time
from typing import Any

import httpx

from bank.common.identity import issue_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
    HEADER_SERVICE_KEY,
)
from bank.common.keys import load_agent_keys, load_egress_keys, load_service_keys
from scripts.auditor_check import main as auditor_check_main
from scripts.register_agents import register_all_via_http

HEALTH_TARGETS: tuple[tuple[str, str], ...] = (
    ("records", "http://localhost:8010/health"),
    ("control-plane", "http://localhost:8000/health"),
    ("core", "http://localhost:8020/health"),
    ("egress", "http://localhost:8030/health"),
    ("card-vendor", "http://localhost:8401/health"),
    ("model-gateway", "http://localhost:4000/health/liveliness"),
    ("address-change", "http://localhost:8201/health"),
    ("mail-hold", "http://localhost:8202/health"),
    ("open-account", "http://localhost:8203/health"),
    ("close-account", "http://localhost:8204/health"),
    ("orchestrator", "http://localhost:8100/health"),
    ("channel", "http://localhost:8300/health"),
    ("ui", "http://localhost:3000"),
)


async def _wait_for_stack_health(timeout_seconds: float = 90.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    pending = dict(HEALTH_TARGETS)
    async with httpx.AsyncClient(timeout=3.0) as client:
        while pending and time.monotonic() < deadline:
            for name, url in list(pending.items()):
                try:
                    resp = await client.get(url)
                    if resp.status_code < 500:
                        del pending[name]
                except httpx.HTTPError:
                    pass
            if pending:
                await asyncio.sleep(1.0)
    if pending:
        msg = f"Services failed to become healthy within {timeout_seconds}s: {sorted(pending)}"
        raise RuntimeError(msg)


def _verify_docker_network_isolation() -> None:
    """Verify cross-zone bypass calls are blocked by Docker `internal: true` networks."""
    checks: list[tuple[str, list[str]]] = [
        (
            "mail-hold -> control-plane:8000",
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "mail-hold",
                "python",
                "-c",
                (
                    "import urllib.request; "
                    "urllib.request.urlopen('http://control-plane:8000/health', timeout=2)"
                ),
            ],
        ),
        (
            "mail-hold -> card-vendor:8401",
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "mail-hold",
                "python",
                "-c",
                (
                    "import urllib.request; "
                    "urllib.request.urlopen('http://card-vendor:8401/health', timeout=2)"
                ),
            ],
        ),
        (
            "card-vendor -> core:8020",
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "card-vendor",
                "node",
                "-e",
                (
                    "fetch('http://core:8020/health', {signal: AbortSignal.timeout(2000)})"
                    ".then(() => process.exit(0)).catch(() => process.exit(1))"
                ),
            ],
        ),
    ]
    for label, cmd in checks:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            msg = f"Network isolation breach: {label} unexpectedly succeeded!"
            raise AssertionError(msg)
        print(f"  [OK] Network isolation blocked {label} (exit={proc.returncode})")


async def run_compose_e2e(*, skip_docker_exec: bool = False) -> None:
    print("1. Waiting for all 13 Docker Compose services to become healthy...")
    await _wait_for_stack_health()
    print("  [OK] All 13 services healthy.")

    print("2. Registering & approving internal specialists + live TypeScript card-vendor...")
    rows = await register_all_via_http(
        "http://localhost:8000",
        docker_urls=True,
        seed_approvals=True,
        vendor_url="http://localhost:8401",
    )
    approved_names = {str(r["name"]) for r in rows if r.get("status") == "approved"}
    expected_agents = {
        "address_change",
        "mail_hold",
        "open_account",
        "close_account",
        "card_services",
    }
    if expected_agents - approved_names:
        msg = f"Expected approved agents {expected_agents}, got {approved_names}"
        raise AssertionError(msg)

    # Rewrite card_services URL inside catalog if localhost was signed so egress reaches card-vendor
    print(f"  [OK] Approved catalog agents: {sorted(approved_names)}")

    john_tok = issue_identity_token("CUST001", "customer")
    auditor_tok = issue_identity_token("auditor", "auditor")

    async with httpx.AsyncClient(timeout=20.0) as client:
        # 3. UC1 Form Path (0 model calls)
        print("3. Running UC1 Card Freeze (Form path — 0 model calls)...")
        conv1 = (
            await client.post(
                "http://localhost:8300/conversations",
                headers={HEADER_IDENTITY: john_tok},
            )
        ).json()["conversation_id"]

        form_res: dict[str, Any] = (
            await client.post(
                f"http://localhost:8300/conversations/{conv1}/messages",
                headers={HEADER_IDENTITY: john_tok},
                json={
                    "mode": "form",
                    "skill": "freeze_card",
                    "form_data": {"card_token": "credit card ending 4821"},
                },
            )
        ).json()
        if form_res.get("status") != "completed":
            raise AssertionError(f"UC1 form failed: {form_res}")
        req_form_id = str(form_res["request_id"])

        tl_form = (
            await client.get(
                f"http://localhost:8010/requests/{req_form_id}",
                headers={HEADER_IDENTITY: auditor_tok},
            )
        ).json()
        if len(tl_form.get("model_calls") or []) != 0:
            raise AssertionError(f"Expected 0 model calls on form path, got {tl_form}")
        if len(tl_form.get("outside_calls") or []) != 2:
            raise AssertionError(f"Expected 2 outside_calls on form path, got {tl_form}")
        print(f"  [OK] UC1 Form completed (request_id={req_form_id}, model_calls=0).")

        # 4. UC1 Chat Path (1 model call through real LiteLLM model-gateway)
        print("4. Running UC1 Card Freeze (Chat path — 1 model call via LiteLLM proxy)...")
        conv2 = (
            await client.post(
                "http://localhost:8300/conversations",
                headers={HEADER_IDENTITY: john_tok},
            )
        ).json()["conversation_id"]

        chat_res: dict[str, Any] = (
            await client.post(
                f"http://localhost:8300/conversations/{conv2}/messages",
                headers={HEADER_IDENTITY: john_tok},
                json={"message": "I lost my credit card ending 4821, please freeze it"},
            )
        ).json()
        if chat_res.get("status") != "completed":
            raise AssertionError(f"UC1 chat failed: {chat_res}")
        req_chat_id = str(chat_res["request_id"])

        # Allow async LiteLLM success callback a brief beat if still flushing to records
        tl_chat: dict[str, Any] = {}
        for _ in range(15):
            tl_chat = (
                await client.get(
                    f"http://localhost:8010/requests/{req_chat_id}",
                    headers={HEADER_IDENTITY: auditor_tok},
                )
            ).json()
            if len(tl_chat.get("model_calls") or []) >= 1:
                break
            await asyncio.sleep(0.2)

        if len(tl_chat.get("model_calls") or []) != 1:
            raise AssertionError(
                f"Expected 1 model call on chat path, got {tl_chat.get('model_calls')}"
            )
        if len(tl_chat.get("outside_calls") or []) != 2:
            raise AssertionError(f"Expected 2 outside_calls on chat path, got {tl_chat}")
        print(f"  [OK] UC1 Chat completed (request_id={req_chat_id}, model_calls=1).")

        # Verify TypeScript card-vendor reconciliation endpoint
        v_cred = load_egress_keys()["card_vendor_credential"]
        v_recon = (
            await client.get(
                "http://localhost:8401/reconciliation",
                headers={"Authorization": f"Bearer {v_cred}"},
            )
        ).json()
        if len(v_recon.get("calls") or []) != 4:
            raise AssertionError(f"Expected 4 vendor calls in reconciliation, got {v_recon}")
        print("  [OK] TypeScript card-vendor /reconciliation verified (4 calls).")

        # 5. Trust Scene A Two-Step Bypass
        print("5. Verifying Trust Scene A two-step bypass...")
        if not skip_docker_exec:
            _verify_docker_network_isolation()

        addr_agent_key = str(load_agent_keys()["address_change"]["key"])
        bypass_req_id = "req_compose_bypass_unapproved"
        bypass_resp = await client.post(
            "http://localhost:8020/customers/CUST001/address",
            headers={
                HEADER_AGENT_KEY: addr_agent_key,
                HEADER_IDENTITY: john_tok,
                HEADER_REQUEST_ID: bypass_req_id,
            },
            json={
                "street": "999 Attacker Way",
                "city": "Springfield",
                "state": "IL",
                "zip_code": "62704",
                "replace_mailing": True,
            },
        )
        if bypass_resp.status_code not in {401, 403}:
            raise AssertionError(
                f"Expected core to refuse unapproved mutation, got {bypass_resp.status_code}"
            )
        tl_bypass = (
            await client.get(
                f"http://localhost:8010/requests/{bypass_req_id}",
                headers={HEADER_IDENTITY: auditor_tok},
            )
        ).json()
        blocked_events = [
            e for e in (tl_bypass.get("events") or []) if e.get("type") == "blocked_attempt"
        ]
        if not blocked_events:
            raise AssertionError(f"Expected blocked_attempt event, got {tl_bypass}")
        print("  [OK] Unapproved direct call to core refused and recorded as blocked_attempt.")

        # 6. Write daily anchor & run auditor_check
        print("6. Writing daily anchor and running auditor_check...")
        cp_svc_key = load_service_keys()["control_plane"]
        anc_resp = await client.post(
            "http://localhost:8010/anchor",
            headers={HEADER_SERVICE_KEY: cp_svc_key},
        )
        anc_resp.raise_for_status()

    rc = auditor_check_main(
        [
            "--records-url",
            "http://localhost:8010",
            "--control-plane-url",
            "http://localhost:8000",
            "--core-url",
            "http://localhost:8020",
            "--vendor-url",
            "http://localhost:8401",
        ]
    )
    if rc != 0:
        raise AssertionError(f"auditor_check exited with non-zero status {rc}")
    print("Compose end-to-end verification PASSED.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Docker Compose E2E checks.")
    parser.add_argument(
        "--docker-exec",
        action="store_true",
        help="Explicitly enable `docker compose exec` network isolation checks (default).",
    )
    parser.add_argument(
        "--skip-docker-exec",
        action="store_true",
        help="Skip `docker compose exec` network checks when running inside a helper container.",
    )
    args = parser.parse_args(argv)
    asyncio.run(run_compose_e2e(skip_docker_exec=args.skip_docker_exec))
    return 0


if __name__ == "__main__":
    sys.exit(main())
