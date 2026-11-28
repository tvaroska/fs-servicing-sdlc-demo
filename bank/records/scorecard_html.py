"""Standalone GM3 Light compliance scorecard HTML template renderer (`--html`)."""

from __future__ import annotations

import html
from collections.abc import Mapping
from typing import Any

_SCORECARD_FAVICON_SVG = (
    "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<rect width='32' height='32' rx='7' fill='%231a73e8'/>"
    "<path d='M8 22h16v2H8zm2-8h3v6h-3zm5 0h3v6h-3zm5 0h3v6h-3zM16 7l9 5H7z' "
    "fill='%23fff'/></svg>"
)

_SCORECARD_STYLES = (
    "body{font-family:Inter,system-ui,sans-serif;background:#f8f9fa;color:#202124;"
    "margin:0;padding:32px;font-variant-numeric:tabular-nums}"
    ".wrap{max-width:980px;margin:0 auto}"
    ".hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}"
    ".grid{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:24px}"
    ".card{background:#fff;border:1px solid #dadce0;border-radius:8px;padding:16px}"
    ".lbl{font-size:12px;color:#5f6368;margin-bottom:6px}.val{font-size:24px;font-weight:600}"
    "table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #dadce0;"
    "border-radius:8px;overflow:hidden;font-size:13px}th,td{text-align:left;padding:10px 12px;"
    "border-bottom:1px solid #dadce0}th{background:#f1f3f4;color:#5f6368;font-weight:600}"
    "code{font-family:monospace;font-size:12px}"
)


def _render_request_rows(recent_requests: list[Mapping[str, Any]]) -> str:
    if not recent_requests:
        return "<tr><td colspan='6'>No requests recorded.</td></tr>"
    rows = [
        f"<tr><td><code>{html.escape(str(r.get('request_id') or ''))}</code></td>"
        f"<td>{html.escape(str(r.get('outcome') or ''))}</td>"
        f"<td>{int(r.get('event_count') or 0)}</td><td>{int(r.get('model_calls') or 0)}</td>"
        f"<td>{int(r.get('outside_calls') or 0)}</td>"
        f"<td>{html.escape(', '.join(r.get('receipts') or []) or '—')}</td></tr>"
        for r in recent_requests
    ]
    return "\n".join(rows)


def render_auditor_html(report: Mapping[str, Any]) -> str:
    """Render a standalone GM3 Light compliance scorecard HTML page (`--html`)."""
    passed = bool(report.get("passed"))
    status_label = "PASS — 100% COMPLIANT" if passed else "FAIL — DISCREPANCY DETECTED"
    status_bg, status_fg = ("#e6f4ea", "#137333") if passed else ("#fce8e6", "#c5221f")
    mc = dict(report.get("model_calls_per_request") or {})
    table_body = _render_request_rows(list(report.get("recent_requests") or []))
    chain_lbl = "Valid" if report.get("chain_valid") else "TAMPERED"
    anchor_lbl = "OK" if report.get("anchors_valid") else "FAIL"
    logs_lbl = "100%" if report.get("logs_agree") else "MISMATCH"
    ver_lbl = "Yes" if report.get("versions_stamped") else "No"

    return (
        f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8" />'
        f"<title>Springfield Savings — Auditor Scorecard</title>"
        f'<link rel="icon" href="{_SCORECARD_FAVICON_SVG}" />'
        f"<style>{_SCORECARD_STYLES}"
        f".badge{{padding:6px 14px;border-radius:999px;font-weight:600;font-size:13px;"
        f"background:{status_bg};color:{status_fg}}}</style></head><body><div class='wrap'>"
        "<div class='hdr'><div><h1 style='margin:0;font-size:22px'>"
        "Springfield Savings — Auditor Verification Scorecard</h1>"
        "<p style='margin:4px 0 0;color:#5f6368;font-size:13px'>"
        "Hash chain, daily anchors, cross-log agreement, approval tokens, and scopes</p></div>"
        f"<span class='badge'>{status_label}</span></div><div class='grid'>"
        f"<div class='card'><div class='lbl'>Hash Chain &amp; Signatures</div>"
        f"<div class='val'>{chain_lbl} ({report.get('total_events', 0)})</div></div>"
        f"<div class='card'><div class='lbl'>Daily Anchors Verified</div>"
        f"<div class='val'>{report.get('anchors_checked', 0)} ({anchor_lbl} · "
        f"{report.get('unanchored_events_count', 0)} unanchored)</div></div>"
        f"<div class='card'><div class='lbl'>Cross-Log Agreement</div>"
        f"<div class='val'>{logs_lbl}</div></div>"
        f"<div class='card'><div class='lbl'>Actions Missing Approval</div>"
        f"<div class='val'>{report.get('missing_approvals_count', 0)}</div></div>"
        f"<div class='card'><div class='lbl'>Fields Over-Shared</div>"
        f"<div class='val'>{report.get('overshared_fields_count', 0)}</div></div>"
        f"<div class='card'><div class='lbl'>Blocked Bypasses / Lockouts</div>"
        f"<div class='val'>{report.get('blocked_bypasses', 0)} / "
        f"{report.get('otp_lockouts', 0)}</div></div>"
        f"<div class='card'><div class='lbl'>Versions Stamped</div>"
        f"<div class='val'>{ver_lbl}</div></div>"
        f"<div class='card'><div class='lbl'>Model Calls / Request</div>"
        f"<div class='val'>{mc.get('min', 0)}-{mc.get('max', 0)} "
        f"(avg {mc.get('mean', 0.0)})</div></div></div>"
        "<table><thead><tr><th>Request ID</th><th>Outcome</th><th>Events</th>"
        "<th>Model Calls</th><th>Outside Calls</th><th>Receipts</th></tr></thead>"
        f"<tbody>{table_body}</tbody></table></div></body></html>\n"
    )
