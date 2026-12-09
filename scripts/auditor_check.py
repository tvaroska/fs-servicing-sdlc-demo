#!/usr/bin/env python3
"""Independent compliance verification CLI (`scripts/auditor_check.py`, Build Plan §8.2)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from bank.common.clients import (
    ControlPlaneClient,
    CoreClient,
    EgressClient,
    RecordsClient,
    ServiceClientError,
)
from bank.common.keys import load_public_key_pem
from bank.common.store import SqlBackend
from bank.control_plane.store import CONTROL_PLANE_METADATA
from bank.core.store import CORE_METADATA
from bank.records.anchor import get_anchor_log_path
from bank.records.auditor import evaluate_audit_bundle
from bank.records.bundle import verify_compliance_bundle, write_signed_compliance_bundle
from bank.records.scorecard_html import render_auditor_html
from bank.records.store import RECORDS_METADATA, RecordsStore


async def _run_against_db_dir(db_dir: Path, anchor_path: Path | None) -> dict[str, Any]:
    resolved_anchor = anchor_path or (db_dir / "anchors.log")
    rec_db = db_dir / "records.db"
    if not rec_db.is_file():
        rec_db = db_dir / "rec.db"
    rec_store = RecordsStore(
        backend=SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{rec_db}"),
        anchor_path=resolved_anchor,
    )
    await rec_store.initialize()
    export_data = await rec_store.export_all(viewer_role="auditor")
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

    vendor_recon: dict[str, Any] | None = None
    vendor_json = db_dir / "vendor_reconciliation.json"
    if vendor_json.is_file():
        vendor_recon = json.loads(vendor_json.read_text(encoding="utf-8"))

    pub_pem = load_public_key_pem("records_signing")
    return evaluate_audit_bundle(
        export_data,
        anchor_path=resolved_anchor,
        public_key_pem=pub_pem,
        catalog_entries=catalog_entries,
        core_receipts=core_receipts,
        vendor_reconciliation=vendor_recon,
    )


async def _run_against_http(
    records_url: str,
    control_plane_url: str | None,
    core_url: str | None,
    *,
    egress_url: str | None = None,
    anchor_path: Path | None = None,
    records_client: httpx.AsyncClient | None = None,
    control_plane_client: httpx.AsyncClient | None = None,
    core_client: httpx.AsyncClient | None = None,
    egress_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    resolved_anchor = get_anchor_log_path(anchor_path)
    rec_typed = RecordsClient(
        http_client=records_client,
        base_url=records_url,
        caller_service="auditor",
        timeout=120.0,
    )
    cp_typed = (
        ControlPlaneClient(
            http_client=control_plane_client,
            base_url=control_plane_url,
            caller_service="auditor",
        )
        if (control_plane_url or control_plane_client is not None)
        else None
    )
    core_typed = (
        CoreClient(
            http_client=core_client,
            base_url=core_url,
            caller_agent="auditor",
        )
        if (core_url or core_client is not None)
        else None
    )
    egress_typed = (
        EgressClient(
            http_client=egress_client,
            base_url=egress_url,
            caller_agent="auditor",
        )
        if (egress_url or egress_client is not None)
        else None
    )

    try:
        export_model = await rec_typed.export_audit(caller_service="auditor")
        export_data = export_model.model_dump(mode="json")

        catalog_entries: list[dict[str, Any]] | None = None
        if cp_typed is not None:
            try:
                cat_list = await cp_typed.list_catalog(caller_service="auditor")
                catalog_entries = [c.model_dump(mode="json") for c in cat_list]
            except ServiceClientError:
                catalog_entries = None

        core_receipts: list[dict[str, Any]] | None = None
        if core_typed is not None:
            try:
                core_receipts = await core_typed.get_reconciliation_receipts(agent_name="auditor")
            except ServiceClientError:
                core_receipts = None

        vendor_recon: dict[str, Any] | None = None
        if egress_typed is not None and catalog_entries is not None:
            approved_vendors = [
                str(entry["name"])
                for entry in catalog_entries
                if entry.get("kind") == "vendor"
                and entry.get("status") == "approved"
                and entry.get("name")
            ]
            merged_calls: list[dict[str, Any]] = []
            merged_cards: dict[str, Any] = {}
            by_vendor: dict[str, Any] = {}
            recon_ok = True
            for vname in approved_vendors:
                try:
                    vr = await egress_typed.get_vendor_reconciliation(vname, caller_agent="auditor")
                except (ServiceClientError, ValueError, KeyError, FileNotFoundError):
                    recon_ok = False
                    break
                by_vendor[vname] = vr
                merged_calls.extend(list(vr.get("calls") or []))
                raw_cards = vr.get("cards")
                if isinstance(raw_cards, Mapping):
                    merged_cards.update(raw_cards)
            if recon_ok:
                vendor_recon = {
                    "calls": merged_calls,
                    "cards": merged_cards,
                    "vendors": by_vendor,
                }
    finally:
        await rec_typed.aclose()
        if cp_typed is not None:
            await cp_typed.aclose()
        if core_typed is not None:
            await core_typed.aclose()
        if egress_typed is not None:
            await egress_typed.aclose()

    pub_pem = load_public_key_pem("records_signing")
    return evaluate_audit_bundle(
        export_data,
        anchor_path=resolved_anchor,
        public_key_pem=pub_pem,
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
        (
            f"  Daily anchors checked  : {anc_cnt} (anchors_valid={anc_ok}, "
            f"unanchored={report.get('unanchored_events_count', 0)})"
        ),
        f"  Cross-log agreement    : {report.get('logs_agree')}",
        f"  Actions missing appr.  : {report.get('missing_approvals_count', 0)}",
        (
            f"  Catalog approvals      : baseline={report.get('baseline_approvals_count', 0)}, "
            f"four-eyes={report.get('four_eyes_approvals_count', 0)}"
        ),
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


def _build_parser() -> argparse.ArgumentParser:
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
        help="Optional explicit path to anchors.log.",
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
        "--egress-url",
        default=os.getenv("FS_EGRESS_URL", "http://localhost:8030"),
        help="Egress Guard HTTP URL for vendor reconciliation.",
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
    parser.add_argument(
        "--bundle-out", type=Path, default=None,
        help="Write detached Ed25519-signed compliance JSON bundle (and .sig) to this path.",
    )
    parser.add_argument(
        "--verify-bundle", type=Path, default=None,
        help="Verify a compliance JSON bundle and detached .sig offline, then exit.",
    )
    return parser


async def main_async(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.verify_bundle is not None:
        res = verify_compliance_bundle(args.verify_bundle)
        verdict = "VALID" if res["valid"] else "INVALID"
        out = (
            json.dumps(res, indent=2)
            if args.emit_json
            else f"Compliance Bundle: {verdict} (signer={res.get('signer')})"
        )
        sys.stdout.write(out + "\n")
        return 0 if res["valid"] else 1

    if args.db_dir is not None:
        report = await _run_against_db_dir(args.db_dir, args.anchor_path)
        source: dict[str, Any] = {"mode": "db_dir"}
    else:
        report = await _run_against_http(
            args.records_url,
            args.control_plane_url,
            args.core_url,
            egress_url=args.egress_url,
            anchor_path=args.anchor_path,
        )
        source = {"mode": "http", "records_url": args.records_url}

    if args.html is not None:
        args.html.parent.mkdir(parents=True, exist_ok=True)
        args.html.write_text(render_auditor_html(report), encoding="utf-8")

    if args.bundle_out is not None:
        write_signed_compliance_bundle(args.bundle_out, report, source=source)

    if args.emit_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(_format_text_summary(report) + "\n")

    return 0 if report.get("passed") else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    raise SystemExit(main())
