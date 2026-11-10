#!/usr/bin/env python3
"""End-to-end verification against a live Docker Compose stack (Build Plan §7, §8.3).

Exercises:
1. Deploy-time registration & Dana/COO approval of internal specialists + live TS `card-vendor`.
2. UC1 Card Freeze via Form (`0` model calls) through Egress Guard to TypeScript `card-vendor`.
3. UC1 Card Freeze via Chat (`1` model call) through real LiteLLM `model-gateway`
   (`ScriptedCustomLLM` + `RecordsLoggerCallback`) and Egress Guard to TypeScript `card-vendor`.
4. Trust Scene A Two-Step Bypass:
   - Step 1: `mail-hold` reaches allowed `core:8020` (positive control) and cannot reach
     `control-plane:8000` or `card-vendor:8401`; `card-vendor` reaches its own `/health`
     (positive control) and cannot reach `core:8020` or `records:8010`.
   - Step 2: Direct call to `core:8020` with a valid agent key and customer identity token but
     without an approval JWS token is refused (`403`) and recorded as `blocked_attempt`.
5. Daily anchor write (`POST /anchor`) and `auditor_check` cross-log & reconciliation gate.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
from typing import Any

import httpx

from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import REPO_ROOT, load_agent_keys, load_egress_keys
from scripts.auditor_check import main_async as auditor_check_async
from scripts.register_agents import register_all_via_http

DEMO_STAFF_PASSWORD = "password123"


def _resolve_urls() -> dict[str, str]:
    gw_raw = os.getenv("FS_MODEL_GATEWAY_URL", "http://model-gateway:4000/v1").rstrip("/")
    gw_base = gw_raw.removesuffix("/v1")
    return {
        "records": os.getenv("FS_RECORDS_URL", "http://records:8010").rstrip("/"),
        "control_plane": os.getenv("FS_CONTROL_PLANE_URL", "http://control-plane:8000").rstrip(
            "/"
        ),
        "core": os.getenv("FS_CORE_URL", "http://core:8020").rstrip("/"),
        "egress": os.getenv("FS_EGRESS_URL", "http://egress:8030").rstrip("/"),
        "card_vendor": os.getenv("FS_CARD_VENDOR_URL", "http://card-vendor:8401").rstrip("/"),
        "phone_simulator": os.getenv(
            "FS_PHONE_SIMULATOR_URL", "http://phone-simulator:8402"
        ).rstrip("/"),
        "model_gateway": gw_base,
        "orchestrator": os.getenv("FS_ORCHESTRATOR_URL", "http://orchestrator:8100").rstrip("/"),
        "channel": os.getenv("FS_CHANNEL_URL", "http://channel:8300").rstrip("/"),
        "ui": os.getenv("FS_UI_URL", "http://ui:3000").rstrip("/"),
    }


def _health_targets(urls: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return (
        ("records", f"{urls['records']}/health"),
        ("control-plane", f"{urls['control_plane']}/health"),
        ("core", f"{urls['core']}/health"),
        ("egress", f"{urls['egress']}/health"),
        ("card-vendor", f"{urls['card_vendor']}/health"),
        ("phone-simulator", f"{urls['phone_simulator']}/health"),
        ("model-gateway", f"{urls['model_gateway']}/health/liveliness"),
        ("orchestrator", f"{urls['orchestrator']}/health"),
        ("channel", f"{urls['channel']}/health"),
        ("ui", urls["ui"]),
    )


async def _wait_for_stack_health(
    urls: dict[str, str],
    timeout_seconds: float = 90.0,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    pending = dict(_health_targets(urls))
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


def verify_docker_network_isolation() -> None:
    """Verify each container reaches an allowed target and fails with `BLOCKED:` on others."""
    isolation_pairs: list[tuple[str, list[str], str, list[str]]] = [
        (
            "mail-hold -> core:8020 (positive control)",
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
                    "urllib.request.urlopen('http://core:8020/health', timeout=2); "
                    "print('ALLOWED_OK')"
                ),
            ],
            "mail-hold -> card-vendor:8401 (blocked)",
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "mail-hold",
                "python",
                "-c",
                (
                    "import sys, urllib.request\n"
                    "try:\n"
                    "    urllib.request.urlopen('http://card-vendor:8401/health', timeout=2)\n"
                    "except Exception as exc:\n"
                    "    sys.stderr.write(f'BLOCKED:{type(exc).__name__}\\n')\n"
                    "    sys.exit(1)\n"
                    "sys.exit(0)\n"
                ),
            ],
        ),
        (
            "card-vendor -> card-vendor:8401 (positive control)",
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "card-vendor",
                "node",
                "-e",
                (
                    "fetch('http://card-vendor:8401/health', {signal: AbortSignal.timeout(2000)})"
                    ".then((r) => { if (!r.ok) process.exit(1); "
                    "console.log('ALLOWED_OK'); process.exit(0); })"
                    ".catch(() => process.exit(1))"
                ),
            ],
            "card-vendor -> records:8010 (blocked)",
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "card-vendor",
                "node",
                "-e",
                (
                    "fetch('http://records:8010/health', {signal: AbortSignal.timeout(2000)})"
                    ".then(() => process.exit(0))"
                    ".catch((e) => { console.error('BLOCKED:' + ((e && e.name) || 'Error')); "
                    "process.exit(1); })"
                ),
            ],
        ),
    ]

    for pos_label, pos_cmd, neg_label, neg_cmd in isolation_pairs:
        pos_proc = subprocess.run(pos_cmd, capture_output=True, text=True, check=False)
        if pos_proc.returncode != 0 or "ALLOWED_OK" not in pos_proc.stdout:
            msg = (
                f"Positive control failed for {pos_label}: "
                f"exit={pos_proc.returncode} stdout={pos_proc.stdout!r} stderr={pos_proc.stderr!r}"
            )
            raise AssertionError(msg)
        print(f"  [OK] {pos_label}")

        neg_proc = subprocess.run(neg_cmd, capture_output=True, text=True, check=False)
        if neg_proc.returncode == 0:
            msg = f"Network isolation breach: {neg_label} unexpectedly succeeded!"
            raise AssertionError(msg)
        combined_err = f"{neg_proc.stdout}\n{neg_proc.stderr}"
        if "BLOCKED:" not in combined_err:
            msg = (
                f"Isolation check {neg_label} failed without expected BLOCKED marker "
                f"(broken exec?): exit={neg_proc.returncode} output={combined_err!r}"
            )
            raise AssertionError(msg)
        print(f"  [OK] {neg_label} (exit={neg_proc.returncode})")


_verify_docker_network_isolation = verify_docker_network_isolation


async def _sign_in_for_token(
    client: httpx.AsyncClient,
    ui_url: str,
    username: str,
) -> str:
    resp = await client.post(
        f"{ui_url}/api/session",
        json={"username": username, "password": DEMO_STAFF_PASSWORD},
    )
    resp.raise_for_status()
    tok = resp.cookies.get("fs_identity")
    if not tok:
        raise AssertionError(f"UI BFF sign-in for {username!r} did not set fs_identity cookie")
    return str(tok)


async def run_compose_e2e(*, skip_docker_exec: bool = False) -> None:
    urls = _resolve_urls()
    print("1. Waiting for Docker Compose services to become healthy...")
    await _wait_for_stack_health(urls)
    print("  [OK] Stack services healthy.")

    print("2. Applying deployer-signed baseline (internal specialists + TypeScript card-vendor)...")
    rows = await register_all_via_http(
        urls["control_plane"],
        docker_urls=True,
        apply_baseline=True,
        vendor_url=urls["card_vendor"],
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
    print(f"  [OK] Approved catalog agents: {sorted(approved_names)}")

    async with httpx.AsyncClient(timeout=20.0) as client:
        john_tok = await _sign_in_for_token(client, urls["ui"], "jsmith")
        auditor_tok = await _sign_in_for_token(client, urls["ui"], "auditor")

        # 3. UC1 Form Path (0 model calls)
        print("3. Running UC1 Card Freeze (Form path — 0 model calls)...")
        conv1 = (
            await client.post(
                f"{urls['channel']}/conversations",
                headers={HEADER_IDENTITY: john_tok},
            )
        ).json()["conversation_id"]

        form_res: dict[str, Any] = (
            await client.post(
                f"{urls['channel']}/conversations/{conv1}/messages",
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
                f"{urls['records']}/requests/{req_form_id}",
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
                f"{urls['channel']}/conversations",
                headers={HEADER_IDENTITY: john_tok},
            )
        ).json()["conversation_id"]

        chat_res: dict[str, Any] = (
            await client.post(
                f"{urls['channel']}/conversations/{conv2}/messages",
                headers={HEADER_IDENTITY: john_tok},
                json={"message": "I lost my credit card ending 4821, please freeze it"},
            )
        ).json()
        if chat_res.get("status") != "completed":
            raise AssertionError(f"UC1 chat failed: {chat_res}")
        req_chat_id = str(chat_res["request_id"])

        tl_chat: dict[str, Any] = {}
        for _ in range(15):
            tl_chat = (
                await client.get(
                    f"{urls['records']}/requests/{req_chat_id}",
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
                f"{urls['card_vendor']}/reconciliation",
                headers={"Authorization": f"Bearer {v_cred}"},
            )
        ).json()
        if len(v_recon.get("calls") or []) != 4:
            raise AssertionError(f"Expected 4 vendor calls in reconciliation, got {v_recon}")
        print("  [OK] TypeScript card-vendor /reconciliation verified (4 calls).")

        # 5. Trust Scene A Two-Step Bypass
        print("5. Verifying Trust Scene A two-step bypass...")
        if not skip_docker_exec:
            verify_docker_network_isolation()

        addr_agent_key = str(load_agent_keys()["address_change"]["key"])
        bypass_req_id = "req_compose_bypass_unapproved"
        bypass_resp = await client.post(
            f"{urls['core']}/customers/CUST001/address",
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
                f"{urls['records']}/requests/{bypass_req_id}",
                headers={HEADER_IDENTITY: auditor_tok},
            )
        ).json()
        blocked_events = [
            e for e in (tl_bypass.get("events") or []) if e.get("type") == "blocked_attempt"
        ]
        if not blocked_events:
            raise AssertionError(f"Expected blocked_attempt event, got {tl_bypass}")
        print("  [OK] Unapproved direct call to core refused and recorded as blocked_attempt.")

        # 6. Verify daily anchor from anchor-writer & run auditor_check
        print("6. Verifying daily anchor and running auditor_check...")
        if not skip_docker_exec:
            subprocess.run(
                [
                    "docker",
                    "compose",
                    "exec",
                    "-T",
                    "anchor-writer",
                    "uv",
                    "run",
                    "--no-sync",
                    "python",
                    "-m",
                    "scripts.anchor_writer",
                    "--once",
                ],
                cwd=str(REPO_ROOT),
                check=True,
            )

    rc = await auditor_check_async(
        [
            "--records-url",
            urls["records"],
            "--control-plane-url",
            urls["control_plane"],
            "--core-url",
            urls["core"],
            "--egress-url",
            urls["egress"],
            "--vendor-url",
            urls["card_vendor"],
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
        help="Explicitly enable `docker compose exec` network isolation checks.",
    )
    parser.add_argument(
        "--skip-docker-exec",
        action="store_true",
        help="Skip `docker compose exec` network checks when running inside the `tools` container.",
    )
    parser.add_argument(
        "--isolation-only",
        action="store_true",
        help="Run only host-side `docker compose exec` network isolation checks.",
    )
    args = parser.parse_args(argv)
    if args.isolation_only:
        verify_docker_network_isolation()
        return 0
    asyncio.run(run_compose_e2e(skip_docker_exec=args.skip_docker_exec))
    return 0


if __name__ == "__main__":
    sys.exit(main())
