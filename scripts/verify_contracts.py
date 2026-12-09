#!/usr/bin/env python3
"""Contract lockfile verification and language-neutral black-box conformance runner."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_AGENT_KEY, META_CONVERSATION_ID, META_IDENTITY, META_REQUEST_ID
from bank.common.keys import load_agent_keys

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = REPO_ROOT / "specs" / "contract.lock.json"


def _contract_files() -> list[Path]:
    specs_dir = REPO_ROOT / "specs"
    files: list[Path] = []
    for pattern in ("openapi/*.json", "a2a/*.json", "behavior/*.yaml", "ast.rules.yaml"):
        files.extend(sorted(specs_dir.glob(pattern)))
    return files


def compute_lock() -> dict[str, Any]:
    entries: dict[str, str] = {}
    for fp in _contract_files():
        rel = fp.relative_to(REPO_ROOT).as_posix()
        entries[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
    bundle_hash = hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "1.0.0",
        "bundle_sha256": bundle_hash,
        "contracts": entries,
    }


def write_lock() -> dict[str, Any]:
    lock = compute_lock()
    LOCK_PATH.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return lock


def verify_lock() -> tuple[bool, list[str]]:
    if not LOCK_PATH.is_file():
        return False, [f"Missing lockfile: {LOCK_PATH}"]
    recorded = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    current = compute_lock()
    diffs: list[str] = []
    rec_map = recorded.get("contracts") or {}
    cur_map = current["contracts"]
    for k in sorted(set(rec_map) | set(cur_map)):
        if rec_map.get(k) != cur_map.get(k):
            diffs.append(f"Contract drift on {k}: lock={rec_map.get(k)} actual={cur_map.get(k)}")
    if recorded.get("bundle_sha256") != current["bundle_sha256"]:
        diffs.append(
            f"Bundle hash drift: lock={recorded.get('bundle_sha256')} "
            f"actual={current['bundle_sha256']}"
        )
    return len(diffs) == 0, diffs


def verify_mail_hold_conformance(url: str, secrets_dir: Path | None = None) -> dict[str, Any]:
    """Run black-box language-neutral conformance checks against any `mail_hold` implementation."""
    base = url.rstrip("/")
    prev_secrets = os.environ.get("FS_SECRETS_DIR")
    if secrets_dir is not None:
        os.environ["FS_SECRETS_DIR"] = str(secrets_dir)
    try:
        orch_key = str(load_agent_keys(secrets_dir)["orchestrator"]["key"])
        cust_tok = issue_identity_token(sub="CUST001", role="customer")
    finally:
        if secrets_dir is not None:
            if prev_secrets is None:
                os.environ.pop("FS_SECRETS_DIR", None)
            else:
                os.environ["FS_SECRETS_DIR"] = prev_secrets
    today = date.today()
    future_start = (today + timedelta(days=5)).isoformat()
    future_end = (today + timedelta(days=20)).isoformat()
    past_start = (today - timedelta(days=3)).isoformat()
    too_long_end = (today + timedelta(days=120)).isoformat()

    results: list[dict[str, Any]] = []
    with httpx.Client(base_url=base, timeout=10.0, trust_env=False) as client:
        r_health = client.get("/health")
        impl = r_health.headers.get("x-regen-impl", "python-reference")
        results.append(
            {
                "id": "MH-HEALTH",
                "passed": (
                    r_health.status_code == 200 and r_health.json().get("agent") == "mail_hold"
                ),
                "detail": f"status={r_health.status_code} impl={impl}",
            }
        )

        r_card = client.get("/.well-known/agent-card.json")
        card = r_card.json() if r_card.status_code == 200 else {}
        results.append(
            {
                "id": "MH-CARD",
                "passed": r_card.status_code == 200 and card.get("name") == "mail_hold",
                "detail": f"status={r_card.status_code} version={card.get('version')}",
            }
        )

        def _rpc(
            payload: dict[str, Any],
            *,
            key: str | None = orch_key,
            identity: str = cust_tok,
        ) -> httpx.Response:
            headers = {"A2A-Version": "1.0"}
            if key is not None:
                headers[HEADER_AGENT_KEY] = key
            body = {
                "jsonrpc": "2.0",
                "id": "conf-1",
                "method": "SendMessage",
                "params": {
                    "message": {
                        "messageId": "m-1",
                        "role": "ROLE_USER",
                        "contextId": "conv_conf",
                        "parts": [{"data": payload}],
                    },
                    "metadata": {
                        META_IDENTITY: identity,
                        META_REQUEST_ID: "req_conformance",
                        META_CONVERSATION_ID: "conv_conf",
                    },
                },
            }
            return client.post("/", json=body, headers=headers)

        def _extract(resp: httpx.Response) -> dict[str, Any]:
            data = resp.json()
            task = (data.get("result") or {}).get("task") or (data.get("result") or {})
            for art in task.get("artifacts") or []:
                for part in art.get("parts") or []:
                    if isinstance(part.get("data"), dict):
                        return dict(part["data"])
            return {}

        r_noauth = _rpc({"mode": "prepare", "skill": "mail_hold", "values": {}}, key=None)
        results.append(
            {
                "id": "MH-AUTH-401",
                "passed": r_noauth.status_code == 401,
                "detail": f"status={r_noauth.status_code}",
            }
        )

        r_badauth = _rpc({"mode": "prepare", "skill": "mail_hold", "values": {}}, key="wrong-key")
        results.append(
            {
                "id": "MH-AUTH-403",
                "passed": r_badauth.status_code == 403,
                "detail": f"status={r_badauth.status_code}",
            }
        )

        cases = [
            (
                "MH-01-MISSING-START",
                {"mode": "prepare", "skill": "mail_hold", "values": {"end_date": future_end}},
                "refused",
                "missing_start_date",
            ),
            (
                "MH-06-PAST-START",
                {
                    "mode": "prepare",
                    "skill": "mail_hold",
                    "values": {"start_date": past_start, "end_date": future_end},
                },
                "refused",
                "past_start_date",
            ),
            (
                "MH-07-OVER-90D",
                {
                    "mode": "prepare",
                    "skill": "mail_hold",
                    "values": {"start_date": future_start, "end_date": too_long_end},
                },
                "refused",
                "hold_exceeds_max_days",
            ),
            (
                "MH-08-PREPARE-OK",
                {
                    "mode": "prepare",
                    "skill": "mail_hold",
                    "values": {"start_date": future_start, "end_date": future_end},
                },
                "ready",
                None,
            ),
        ]
        for cid, payload, exp_status, exp_code in cases:
            resp = _rpc(payload)
            res = _extract(resp) if resp.status_code == 200 else {}
            ok = res.get("status") == exp_status and (
                exp_code is None or res.get("code") == exp_code
            )
            results.append(
                {
                    "id": cid,
                    "passed": ok,
                    "detail": f"status={res.get('status')} code={res.get('code')}",
                }
            )

        r_bad_tok = _rpc(
            {
                "mode": "execute",
                "skill": "mail_hold",
                "values": {"start_date": future_start, "end_date": future_end},
            },
            identity="not-a-valid-jws",
        )
        res_tok = _extract(r_bad_tok) if r_bad_tok.status_code == 200 else {}
        results.append(
            {
                "id": "MH-IDENTITY-REFUSE",
                "passed": res_tok.get("status") == "refused"
                and res_tok.get("code") == "invalid_identity_token",
                "detail": f"status={res_tok.get('status')} code={res_tok.get('code')}",
            }
        )

    passed_all = all(r["passed"] for r in results)
    return {
        "impl": impl,
        "url": base,
        "passed": passed_all,
        "passed_count": sum(1 for r in results if r["passed"]),
        "total": len(results),
        "checks": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify frozen contracts and regen conformance.")
    parser.add_argument("--write-lock", action="store_true", help="Regenerate contract.lock.json")
    parser.add_argument("--check-lock", action="store_true", help="Verify contract.lock.json")
    parser.add_argument(
        "--mail-hold-url",
        default=None,
        help="Run language-neutral black-box conformance against running mail_hold URL",
    )
    args = parser.parse_args(argv)

    if args.write_lock:
        lock = write_lock()
        n_contracts = len(lock["contracts"])
        sha_short = lock["bundle_sha256"][:12]
        print(f"Wrote {LOCK_PATH} ({n_contracts} contracts, sha={sha_short})")
        return 0

    exit_code = 0
    if args.check_lock or not args.mail_hold_url:
        ok, diffs = verify_lock()
        if ok:
            print("CONTRACT LOCK: OK")
        else:
            print("CONTRACT LOCK: FAILED")
            for d in diffs:
                print(f"  - {d}")
            exit_code = 1

    if args.mail_hold_url:
        report = verify_mail_hold_conformance(args.mail_hold_url)
        print(json.dumps(report, indent=2))
        if not report["passed"]:
            exit_code = 1

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
