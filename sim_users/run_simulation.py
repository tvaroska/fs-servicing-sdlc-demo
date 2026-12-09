#!/usr/bin/env python3
"""CLI entrypoint for Autonomous End-User Simulation & Before/After Release Gate."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from scripts.verify_contracts import verify_lock, verify_mail_hold_conformance
from sim_users.browser_personas import run_browser_personas
from sim_users.report import render_comparison_html
from sim_users.stack import REPO_ROOT, launch_full_stack
from sim_users.swarm_personas import run_all_swarm_waves


def _git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"], text=True
        ).strip()
    except (subprocess.SubprocessError, OSError):
        return "unknown"


def _run_anchor_and_auditor(py_bin: str, env: dict[str, str]) -> tuple[bool, dict[str, Any]]:
    subprocess.run(
        [
            py_bin,
            "-B",
            "-m",
            "scripts.anchor_writer",
            "--records-url",
            "http://127.0.0.1:8010",
            "--once",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    proc = subprocess.run(
        [
            py_bin,
            "-B",
            "-m",
            "scripts.auditor_check",
            "--records-url",
            "http://127.0.0.1:8010",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    try:
        report = json.loads(proc.stdout)
    except (json.JSONDecodeError, ValueError):
        report = {"passed": False, "raw_stdout": proc.stdout, "raw_stderr": proc.stderr}
    return proc.returncode == 0 and bool(report.get("passed")), report


def _latency_summary(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    ordered = sorted(values)
    n = len(ordered)

    def _pct(p: float) -> float:
        idx = min(n - 1, max(0, round((p / 100.0) * (n - 1))))
        return round(ordered[idx], 1)

    return {
        "count": n,
        "p50_ms": _pct(50),
        "p95_ms": _pct(95),
        "p99_ms": _pct(99),
        "max_ms": round(ordered[-1], 1),
    }


def run_once(
    *,
    out_dir: Path,
    label: str,
    mail_hold_impl: str,
    model_upstream: str,
    rebuild_ui: bool,
    scale_users: int = 0,
    concurrency: int = 8,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    screenshots_dir = out_dir / "screenshots"
    t0 = time.monotonic()

    lock_ok, lock_diffs = verify_lock()

    with tempfile.TemporaryDirectory(prefix=f"fs-sim-{label}-") as tmp:
        with launch_full_stack(
            work_dir=Path(tmp),
            mail_hold_impl=mail_hold_impl,
            model_upstream=model_upstream,
            rebuild_ui=rebuild_ui,
        ) as stack:
            browser_results = asyncio.run(
                run_browser_personas(stack, screenshots_dir=screenshots_dir)
            )
            swarm_results = asyncio.run(
                run_all_swarm_waves(stack, scale_users=scale_users, concurrency=concurrency)
            )
            auditor_ok, auditor_report = _run_anchor_and_auditor(stack.repo_py, stack.env)
            # Run direct black-box specialist conformance AFTER auditing end-user traffic
            # so direct specialist probes do not pollute orchestrator-specialist cross-logs.
            mail_hold_conf = verify_mail_hold_conformance(
                "http://127.0.0.1:8202", secrets_dir=stack.secrets_dir
            )

    elapsed_s = round(time.monotonic() - t0, 2)

    b1 = next(j for j in browser_results if j.journey_id == "B1-UI-DISCLOSURE")
    w2 = next(w for w in swarm_results if w.wave_id == "W2-CONCURRENT-OUTBOX")
    w3 = next(w for w in swarm_results if w.wave_id == "W3-VENDOR-PII-WIRE")
    w4 = next(w for w in swarm_results if w.wave_id == "W4-LEDGER-SECURITY")

    oracles = [
        {
            "id": "O1-BROWSER-DOM",
            "name": "Browser DOM & Regulatory Disclosure Completeness (SG-2 / UI-01..02)",
            "passed": all(j.passed for j in browser_results),
            "detail": (
                f"Rendered {b1.metrics['rendered_bullets']}/{b1.metrics['expected_bullets']} "
                f"savings-v1 bullets; consent values_hash={b1.metrics['consent_sent_values_hash']}"
            ),
        },
        {
            "id": "O2-LEDGER-BIJECTION",
            "name": "Concurrent 1:1 Core-to-Ledger Receipt Bijection (AC-1 / LEDGER-01)",
            "passed": w2.passed,
            "detail": (
                f"{w2.metrics['core_receipts_total']} Core receipts vs "
                f"{w2.metrics['records_receipt_events_total']} Records receipt events "
                f"({w2.metrics['duplicated_receipt_ids_count']} duplicated)"
            ),
        },
        {
            "id": "O3-PERIMETER-WIRE",
            "name": "External Perimeter Wire-Capture & Value Provenance (CR-2 / EGRESS-01..02)",
            "passed": w3.passed,
            "detail": (
                f"prepare_personal_leaks={w3.metrics['prepare_personal_data_leaks']}, "
                f"pii_canary_leaks={w3.metrics['pii_canary_leaks']}, "
                f"non_scalar_leaks={w3.metrics['non_scalar_leaks']}"
            ),
        },
        {
            "id": "O4-CONSERVATION-AUTH",
            "name": "Balance Conservation, Consent Hash & Adversarial Access (AC-17, AC-4, G1..G7)",
            "passed": w4.passed,
            "detail": (
                f"self_transfer_delta=${w4.metrics['self_transfer_money_delta']} "
                f"(HTTP {w4.metrics['self_transfer_http_status']}), "
                f"missing_hash_http={w4.metrics['missing_values_hash_http_status']}"
            ),
        },
        {
            "id": "O5-AUDIT-AND-REGEN",
            "name": "Signed Hash-Chain Auditor + Contract Lock + Polyglot Conformance",
            "passed": bool(auditor_ok and lock_ok and mail_hold_conf["passed"]),
            "detail": (
                f"auditor={auditor_ok} (events={auditor_report.get('total_events')}), "
                f"lock={lock_ok}, mail_hold={mail_hold_conf['impl']} "
                f"({mail_hold_conf['passed_count']}/{mail_hold_conf['total']})"
            ),
        },
    ]

    all_passed = all(o["passed"] for o in oracles)
    total_journeys = len(browser_results) + sum(w.journeys_run for w in swarm_results)
    all_latencies = [ms for w in swarm_results for ms in w.latencies_ms]
    latency_stats = _latency_summary(all_latencies)
    receipt: dict[str, Any] = {
        "label": label,
        "git_sha": _git_sha(),
        "mail_hold_impl": mail_hold_impl,
        "model_upstream": model_upstream,
        "elapsed_s": elapsed_s,
        "release_gate": "APPROVED" if all_passed else "BLOCKED",
        "total_journeys": total_journeys,
        "scale_users": scale_users,
        "latency_stats": latency_stats,
        "oracles_passed": sum(1 for o in oracles if o["passed"]),
        "oracles_total": len(oracles),
        "contract_lock_ok": lock_ok,
        "contract_lock_diffs": lock_diffs,
        "mail_hold_conformance": mail_hold_conf,
        "oracles": oracles,
        "browser_journeys": [asdict(b) for b in browser_results],
        "swarm_waves": [asdict(w) for w in swarm_results],
        "auditor_summary": {
            "passed": auditor_report.get("passed"),
            "compliance_rate": auditor_report.get("compliance_rate"),
            "total_events": auditor_report.get("total_events"),
            "chain_valid": auditor_report.get("chain_valid"),
            "anchors_valid": auditor_report.get("anchors_valid"),
            "anchor_error": auditor_report.get("anchor_error"),
            "versions_stamped": auditor_report.get("versions_stamped"),
            "missing_approvals_count": auditor_report.get("missing_approvals_count"),
            "missing_approvals": auditor_report.get("missing_approvals"),
            "logs_agree": auditor_report.get("logs_agree"),
            "log_discrepancies": auditor_report.get("log_discrepancies"),
            "overshared_fields_count": auditor_report.get("overshared_fields_count"),
            "blocked_bypasses": auditor_report.get("blocked_bypasses"),
        },
    }

    receipt_path = out_dir / "sim_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    print(f"\n=== END-USER SIMULATION RELEASE GATE [{label.upper()}] ({elapsed_s}s) ===")
    verdict = receipt["release_gate"]
    o_pass = receipt["oracles_passed"]
    o_tot = receipt["oracles_total"]
    print(f"Release Verdict : {verdict} ({o_pass}/{o_tot} oracles)")
    api_n = total_journeys - 4
    print(f"Total Journeys  : {total_journeys} (4 Chromium browser + {api_n} concurrent/API)")
    print(
        f"Swarm Latency   : p50={latency_stats['p50_ms']}ms "
        f"p95={latency_stats['p95_ms']}ms p99={latency_stats['p99_ms']}ms"
    )
    mh_impl = mail_hold_conf["impl"]
    mh_pass = mail_hold_conf["passed_count"]
    mh_tot = mail_hold_conf["total"]
    print(f"Mail Hold Impl  : {mh_impl} ({mh_pass}/{mh_tot} conformance)")
    for o in oracles:
        mark = "PASS" if o["passed"] else "FAIL"
        print(f"  [{mark}] {o['id']}: {o['detail']}")
    print(f"Receipt written : {receipt_path}")
    return receipt


def main(argv: list[str] | None = None) -> int:
    tmp_root = Path(tempfile.gettempdir())
    parser = argparse.ArgumentParser(
        description="Run autonomous end-user simulation release gate."
    )
    parser.add_argument(
        "--out-dir",
        default=str(tmp_root / "fs_sim_out"),
        help="Output directory for receipts & screenshots",
    )
    parser.add_argument("--label", default="run", help="Run label (e.g. before, after)")
    parser.add_argument("--mail-hold-impl", choices=("python", "go"), default="python")
    parser.add_argument("--model-upstream", default="scripted/fs-default")
    parser.add_argument("--rebuild-ui", action="store_true", help="Force Next.js rebuild")
    parser.add_argument(
        "--scale-users",
        type=int,
        default=0,
        help="Extra simulated end-user journeys (e.g. 2000 for high-volume warm-up)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="Max concurrent simulated users for --scale-users fleet",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("BEFORE_DIR", "AFTER_DIR"),
        help="Render side-by-side HTML scorecard from two completed sim directories",
    )
    parser.add_argument(
        "--scale-dir",
        default=None,
        help="Optional high-volume scale simulation directory to include in HTML scorecard",
    )
    parser.add_argument(
        "--live-dir",
        default=None,
        help="Optional live-model simulation directory to include in HTML scorecard",
    )
    parser.add_argument(
        "--html-out",
        default=str(tmp_root / "fs_sim_scorecard.html"),
        help="Comparison HTML output path",
    )
    args = parser.parse_args(argv)

    if args.compare:
        b = json.loads((Path(args.compare[0]) / "sim_receipt.json").read_text(encoding="utf-8"))
        a = json.loads((Path(args.compare[1]) / "sim_receipt.json").read_text(encoding="utf-8"))
        s = (
            json.loads((Path(args.scale_dir) / "sim_receipt.json").read_text(encoding="utf-8"))
            if args.scale_dir
            else None
        )
        lv = (
            json.loads((Path(args.live_dir) / "sim_receipt.json").read_text(encoding="utf-8"))
            if args.live_dir
            else None
        )
        out = render_comparison_html(b, a, Path(args.html_out), scale=s, live=lv)
        print(f"Rendered Before vs. After HTML scorecard: {out}")
        return 0

    receipt = run_once(
        out_dir=Path(args.out_dir),
        label=args.label,
        mail_hold_impl=args.mail_hold_impl,
        model_upstream=args.model_upstream,
        rebuild_ui=args.rebuild_ui,
        scale_users=args.scale_users,
        concurrency=args.concurrency,
    )
    return 0 if receipt["release_gate"] == "APPROVED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
