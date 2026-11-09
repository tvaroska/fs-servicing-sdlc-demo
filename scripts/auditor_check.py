#!/usr/bin/env python3
"""Independent compliance verification CLI (`scripts/auditor_check.py`, Build Plan §8.2)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY
from bank.common.keys import load_agent_keys, load_egress_keys
from bank.common.store import SqlBackend
from bank.control_plane.store import CONTROL_PLANE_METADATA
from bank.core.store import CORE_METADATA
from bank.records.auditor import evaluate_audit_bundle, render_auditor_html
from bank.records.store import RECORDS_METADATA, RecordsStore


async def _run_against_db_dir(db_dir: Path, anchor_path: Path | None) -> dict[str, Any]:
    resolved_anchor = anchor_path or (db_dir / "anchors.log")
    rec_db = db_dir / "records.db"
    if not rec_db.is_file():
        rec_db = db_dir / "rec.db"
    rec_store = RecordsStore(
        backend=SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{rec_db}"),
        anchor_path=resolved_anchor if resolved_anchor.is_file() else None,
    )
    await rec_store.initialize()
    export_data = await rec_store.export_all()
    await rec_store.close()

    catalog_entries: list[dict[str, Any]] | None = None
    cp_db = db_dir / "control_plane.db"
    if not cp_db.is_file():
        cp_db = db_dir / "cp.db"
    if cp_db.is_file():
        cp_backend = SqlBackend(CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{cp_db}")
        await cp_backend.initialize()
        catalog_entries = await cp_backend.select_rows("catalog", order_by="name")
        await cp_backend.close()

    core_receipts: list[dict[str, Any]] | None = None
    core_db = db_dir / "core.db"
    if core_db.is_file():
        core_backend = SqlBackend(CORE_METADATA, f"sqlite+aiosqlite:///{core_db}")
        await core_backend.initialize()
        core_receipts = await core_backend.select_rows("receipts", order_by="at")
        await core_backend.close()

    return evaluate_audit_bundle(
        export_data,
        anchor_path=resolved_anchor if resolved_anchor.is_file() else None,
        catalog_entries=catalog_entries,
        core_receipts=core_receipts,
    )


async def _run_against_http(
    records_url: str,
    control_plane_url: str | None,
    core_url: str | None,
    vendor_url: str | None,
) -> dict[str, Any]:
    auditor_tok = issue_identity_token("auditor", "auditor")
    headers = {HEADER_IDENTITY: auditor_tok}
    async with httpx.AsyncClient(timeout=10.0) as client:
        exp_resp = await client.get(f"{records_url.rstrip('/')}/audit-export", headers=headers)
        exp_resp.raise_for_status()
        export_data = exp_resp.json()

        catalog_entries: list[dict[str, Any]] | None = None
        if control_plane_url:
            try:
                cp_resp = await client.get(f"{control_plane_url.rstrip('/')}/catalog")
                if cp_resp.status_code == 200:
                    catalog_entries = list(cp_resp.json().get("agents") or [])
            except httpx.HTTPError:
                pass

        core_receipts: list[dict[str, Any]] | None = None
        if core_url:
            try:
                agent_keys = load_agent_keys()
                rec_key = (agent_keys.get("auditor") or agent_keys["orchestrator"])["key"]
                core_resp = await client.get(
                    f"{core_url.rstrip('/')}/reconciliation/receipts",
                    headers={HEADER_AGENT_KEY: str(rec_key)},
                )
                if core_resp.status_code == 200:
                    core_receipts = list(core_resp.json().get("receipts") or [])
            except (httpx.HTTPError, KeyError, FileNotFoundError):
                pass

        vendor_recon: dict[str, Any] | None = None
        if vendor_url:
            try:
                cred = load_egress_keys().get("card_vendor_credential", "")
                v_resp = await client.get(
                    f"{vendor_url.rstrip('/')}/reconciliation",
                    headers={"Authorization": f"Bearer {cred}"},
                )
                if v_resp.status_code == 200:
                    vendor_recon = v_resp.json()
            except (httpx.HTTPError, FileNotFoundError):
                pass

    return evaluate_audit_bundle(
        export_data,
        catalog_entries=catalog_entries,
        core_receipts=core_receipts,
        vendor_reconciliation=vendor_recon,
    )


def _format_text_summary(report: dict[str, Any]) -> str:
    mc = report.get("model_calls_per_request") or {}
    verdict = "PASS" if report.get("passed") else "FAIL"
    ev_cnt = report.get("total_events", 0)
    chain_ok = report.get("chain_valid")
    anc_cnt = report.get("anchors_checked", 0)
    anc_ok = report.get("anchors_valid")
    ver_ok = report.get("versions_stamped")
    unstamped = report.get("unstamped_events_count", 0)
    blk = report.get("blocked_bypasses", 0)
    lck = report.get("otp_lockouts", 0)
    zcalls = mc.get("zero_call_requests", 0)
    lines = [
        f"Springfield Savings Auditor Check: {verdict}",
        f"  Compliance rate        : {report.get('compliance_rate', 0.0) * 100:.1f}%",
        f"  Events verified        : {ev_cnt} (chain_valid={chain_ok})",
        f"  Daily anchors checked  : {anc_cnt} (anchors_valid={anc_ok})",
        f"  Cross-log agreement    : {report.get('logs_agree')}",
        f"  Actions missing appr.  : {report.get('missing_approvals_count', 0)}",
        f"  Fields over-shared     : {report.get('overshared_fields_count', 0)}",
        f"  Versions stamped       : {ver_ok} (unstamped={unstamped})",
        f"  Blocked bypasses / OTP : {blk} blocked / {lck} lockouts",
        (
            f"  Model calls / request  : min={mc.get('min', 0)}, "
            f"max={mc.get('max', 0)}, mean={mc.get('mean', 0.0)} (zero-call={zcalls})"
        ),
    ]
    for issue in report.get("log_discrepancies") or []:
        lines.append(f"  [DISCREPANCY] {issue}")
    for issue in report.get("missing_approvals") or []:
        lines.append(f"  [MISSING_APPROVAL] {issue}")
    for issue in report.get("overshared_calls") or []:
        lines.append(f"  [OVERSHARED] {issue}")
    if report.get("chain_error"):
        lines.append(f"  [CHAIN_ERROR] {report['chain_error']}")
    if report.get("anchor_error"):
        lines.append(f"  [ANCHOR_ERROR] {report['anchor_error']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Springfield Savings audit invariants.")
    parser.add_argument(
        "--db-dir",
        type=Path,
        default=None,
        help="Directory containing SQLite databases (records.db, control_plane.db, core.db).",
    )
    parser.add_argument(
        "--anchor-path",
        type=Path,
        default=None,
        help="Optional explicit path to anchors.log when running with --db-dir.",
    )
    parser.add_argument(
        "--records-url",
        default=os.getenv("FS_RECORDS_URL", "http://localhost:8010"),
        help="Records HTTP URL when not using --db-dir.",
    )
    parser.add_argument(
        "--control-plane-url",
        default=os.getenv("FS_CONTROL_PLANE_URL", "http://localhost:8000"),
        help="Control Plane HTTP URL for catalog scope checks.",
    )
    parser.add_argument(
        "--core-url",
        default=os.getenv("FS_CORE_URL", "http://localhost:8020"),
        help="Core Banking HTTP URL for receipt reconciliation.",
    )
    parser.add_argument(
        "--vendor-url",
        default=os.getenv("FS_CARD_VENDOR_URL", "http://localhost:8401"),
        help="Card vendor HTTP URL for reconciliation.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Print full JSON report to stdout.",
    )
    parser.add_argument(
        "--html",
        type=Path,
        default=None,
        help="Write standalone HTML compliance scorecard to this file.",
    )
    args = parser.parse_args(argv)

    if args.db_dir is not None:
        report = asyncio.run(_run_against_db_dir(args.db_dir, args.anchor_path))
    else:
        report = asyncio.run(
            _run_against_http(
                args.records_url,
                args.control_plane_url,
                args.core_url,
                args.vendor_url,
            )
        )

    if args.html is not None:
        args.html.parent.mkdir(parents=True, exist_ok=True)
        args.html.write_text(render_auditor_html(report), encoding="utf-8")

    if args.emit_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(_format_text_summary(report) + "\n")

    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
