"""Deterministic compliance scorecard and cross-log auditor check (Build Plan §8.2, Pass E1)."""

from __future__ import annotations

import html
import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from bank.common.events import (
    ZERO_APPROVAL_CORE_ACTIONS,
    PolicyDecidedEventData,
    ReceiptEventData,
    StaffCallbackEventData,
    StaffDecisionEventData,
    TokenIssuedEventData,
    expected_token_actions_for_receipt,
)
from bank.records.anchor import verify_anchors_against_events
from bank.records.chain import (
    TABLE_SIGNED_FIELDS,
    verify_event_chain,
    verify_signed_table_rows,
)

FORBIDDEN_EGRESS_FIELDS: frozenset[str] = frozenset(
    {
        "customer_id",
        "full_name",
        "ssn",
        "account_id",
        "pan",
        "card_number",
        "phone",
        "email",
    }
)
USPS_ALLOWED_FIELDS: frozenset[str] = frozenset({"street", "city", "state", "zip", "zip_code"})
SMS_SIMULATOR_ALLOWED_FIELDS: frozenset[str] = frozenset({"phone", "otp_sms"})
DEFAULT_VENDOR_ALLOWED_FIELDS: frozenset[str] = frozenset({"card_token", "mailing_address"})
_SEQ_ERR_RE = re.compile(r"seq=(\d+)")


def evaluate_audit_bundle(
    export_data: Mapping[str, Any],
    *,
    anchor_path: Path | None = None,
    public_key_pem: bytes | None = None,
    catalog_entries: list[dict[str, Any]] | None = None,
    core_receipts: list[dict[str, Any]] | None = None,
    vendor_reconciliation: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run all `auditor_check` invariants over an exported Records bundle."""
    events: list[dict[str, Any]] = list(export_data.get("events") or [])
    model_calls: list[dict[str, Any]] = list(export_data.get("model_calls") or [])
    outside_calls: list[dict[str, Any]] = list(export_data.get("outside_calls") or [])
    agent_outbound: list[dict[str, Any]] = list(export_data.get("agent_outbound") or [])
    agent_inbound: list[dict[str, Any]] = list(export_data.get("agent_inbound") or [])
    notices: list[dict[str, Any]] = list(export_data.get("notices") or [])
    retention_purges: list[dict[str, Any]] = list(export_data.get("retention_purges") or [])

    # 1. Recompute event chain + ALL non-event table signatures + anchors locally
    chain_res = verify_event_chain(events, public_key_pem=public_key_pem)
    chain_errors = list(chain_res.get("errors") or [])

    table_rows_map: dict[str, list[dict[str, Any]]] = {
        "model_calls": model_calls,
        "outside_calls": outside_calls,
        "agent_outbound": agent_outbound,
        "agent_inbound": agent_inbound,
        "notices": notices,
        "retention_purges": retention_purges,
    }
    for table_name in TABLE_SIGNED_FIELDS:
        t_errs = verify_signed_table_rows(
            table_name,
            table_rows_map.get(table_name, []),
            public_key_pem=public_key_pem,
            allow_redacted_prompts=True,
        )
        chain_errors.extend(t_errs)

    chain_error_str = "; ".join(str(e) for e in chain_errors) if chain_errors else None
    tampered_seq: int | None = None
    if chain_errors:
        seq_match = _SEQ_ERR_RE.search(str(chain_errors[0]))
        if seq_match:
            tampered_seq = int(seq_match.group(1))

    anchor_res = verify_anchors_against_events(
        events,
        anchor_path=anchor_path,
        public_key_pem=public_key_pem,
        now=now,
        require_anchor=True,
    )
    chain_valid = len(chain_errors) == 0
    anchors_valid = bool(anchor_res.get("anchors_valid", False))

    # Index events by request_id
    events_by_req: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        rid = str(ev.get("request_id") or "")
        events_by_req.setdefault(rid, []).append(ev)
    known_request_ids = set(events_by_req.keys())

    # 2. Cross-log agreement & required external sources (fail closed if missing)
    discrepancies: list[str] = []
    if catalog_entries is None:
        discrepancies.append("Control plane catalog source missing or unreachable")
    if core_receipts is None:
        discrepancies.append("Core banking receipt source missing or unreachable")
    if vendor_reconciliation is None:
        discrepancies.append("Card vendor reconciliation source missing or unreachable")

    for table_name, rows in (
        ("model_calls", model_calls),
        ("outside_calls", outside_calls),
        ("agent_outbound", agent_outbound),
        ("agent_inbound", agent_inbound),
    ):
        for row in rows:
            rid = str(row.get("request_id") or "")
            if (
                table_name == "outside_calls"
                and rid == "req_reconciliation"
                and str(row.get("source_agent") or "") in {"records", "auditor"}
                and not row.get("field_names")
            ):
                continue
            if not rid or rid == "req_unknown":
                discrepancies.append(
                    f"{table_name} row id={row.get('id')} has missing request_id"
                )
            elif rid not in known_request_ids:
                discrepancies.append(
                    f"{table_name} row id={row.get('id')} request_id={rid!r} has no audit events"
                )

    vendor_agents: set[str] = (
        {str(e.get("name") or "") for e in catalog_entries if e.get("kind") == "vendor"}
        if catalog_entries is not None
        else {"card_services"}
    )

    outbound_internal: Counter[tuple[str, str, str, str]] = Counter()
    outbound_vendor_reqs: list[tuple[str, str]] = []
    for row in agent_outbound:
        ag = str(row.get("agent") or "")
        st = str(row.get("status") or "")
        rid = str(row.get("request_id") or "")
        mode = str(row.get("mode") or "")
        skill = str(row.get("skill") or "")
        if ag in vendor_agents:
            if st not in {"refused", "unreachable"}:
                outbound_vendor_reqs.append((rid, ag))
        elif st != "unreachable":
            outbound_internal[(rid, ag, mode, skill)] += 1

    inbound_internal: Counter[tuple[str, str, str, str]] = Counter()
    for row in agent_inbound:
        ag = str(row.get("agent") or "")
        rid = str(row.get("request_id") or "")
        mode = str(row.get("mode") or "")
        skill = str(row.get("skill") or "")
        if ag not in vendor_agents:
            inbound_internal[(rid, ag, mode, skill)] += 1

    if outbound_internal != inbound_internal:
        for key in sorted(set(outbound_internal.keys()) | set(inbound_internal.keys())):
            out_n = outbound_internal[key]
            in_n = inbound_internal[key]
            if out_n != in_n:
                discrepancies.append(
                    f"agent_outbound ({out_n}) != agent_inbound ({in_n}) for {key}"
                )

    outside_by_req_dest: Counter[tuple[str, str]] = Counter()
    outside_vendor_ids: set[str] = set()
    for row in outside_calls:
        rid = str(row.get("request_id") or "")
        raw_dest = str(row.get("destination") or "")
        dest_key = raw_dest.removeprefix("vendor:")
        outside_by_req_dest[(rid, dest_key)] += 1
        vcid = str(row.get("vendor_call_id") or "")
        if vcid:
            outside_vendor_ids.add(vcid)

    for rid, ag in outbound_vendor_reqs:
        if outside_by_req_dest[(rid, ag)] == 0:
            discrepancies.append(
                f"Vendor call to {ag!r} in request {rid!r} missing from outside_calls"
            )

    if core_receipts is not None:
        event_receipt_ids = {
            str((ev.get("data") or {}).get("receipt_id") or "")
            for ev in events
            if ev.get("type") == "receipt"
        }
        for cr in core_receipts:
            cr_id = str(cr.get("receipt_id") or "")
            if cr_id and cr_id not in event_receipt_ids:
                discrepancies.append(
                    f"Core receipt {cr_id!r} ({cr.get('action')}) missing from audit events"
                )

    if vendor_reconciliation is not None:
        vendor_calls = list(vendor_reconciliation.get("calls") or [])
        for vc in vendor_calls:
            vcid = str(vc.get("vendor_call_id") or "")
            if vcid and vcid not in outside_vendor_ids:
                discrepancies.append(
                    f"Vendor reconciliation call {vcid!r} missing from bank outside_calls"
                )

    logs_agree = len(discrepancies) == 0

    # 3. Check 0 actions missing required approval & staff call-back gate
    missing_approvals: list[str] = []
    required_by_policy: set[tuple[str, str]] = set()
    issued_tokens_by_jti: dict[str, tuple[str, str]] = {}
    callback_seqs_by_req: dict[str, list[int]] = {}

    for ev in events:
        rid = str(ev.get("request_id") or "")
        etype = str(ev.get("type") or "")
        edata = dict(ev.get("data") or {})
        seq = int(ev.get("seq") or 0)
        if etype == "policy_decided":
            pol = PolicyDecidedEventData.model_validate(edata)
            if pol.requires_approval and pol.action:
                required_by_policy.add((rid, pol.action))
        elif etype == "token_issued":
            tok = TokenIssuedEventData.model_validate(edata)
            if tok.jti:
                issued_tokens_by_jti[tok.jti] = (rid, tok.action)
        elif etype == "staff_callback_logged":
            cb = StaffCallbackEventData.model_validate(edata)
            if cb.outcome == "reached":
                callback_seqs_by_req.setdefault(rid, []).append(seq)
        elif etype == "staff_decision":
            sd = StaffDecisionEventData.model_validate(edata)
            if sd.decision == "approve" and sd.callback == "reached":
                earlier_cbs = [s for s in callback_seqs_by_req.get(rid, []) if s < seq]
                if not earlier_cbs:
                    missing_approvals.append(
                        f"request {rid}: staff_decision at seq={seq} lacks prior callback"
                    )

    checked_receipt_ids: set[str] = set()

    def _verify_receipt_jti(rcpt: ReceiptEventData, req_id: str | None) -> None:
        if rcpt.receipt_id:
            checked_receipt_ids.add(rcpt.receipt_id)
        act = rcpt.action
        if act in ZERO_APPROVAL_CORE_ACTIONS:
            if req_id and (req_id, act) in required_by_policy and not rcpt.approval_jti:
                missing_approvals.append(
                    f"request {req_id}: policy-gated receipt {rcpt.receipt_id!r} ({act}) "
                    "missing approval_jti"
                )
            return

        if not rcpt.approval_jti:
            missing_approvals.append(
                f"receipt {rcpt.receipt_id!r} ({act}) missing approval_jti"
            )
            return
        issued = issued_tokens_by_jti.get(rcpt.approval_jti)
        if issued is None:
            missing_approvals.append(
                f"receipt {rcpt.receipt_id!r} ({act}) references unissued jti={rcpt.approval_jti!r}"
            )
            return
        tok_req_id, tok_action = issued
        allowed_actions = expected_token_actions_for_receipt(act)
        if tok_action not in allowed_actions:
            missing_approvals.append(
                f"receipt {rcpt.receipt_id!r} ({act}) jti={rcpt.approval_jti!r} "
                f"issued for incompatible action {tok_action!r}"
            )
        if req_id and tok_req_id and req_id != tok_req_id:
            missing_approvals.append(
                f"receipt {rcpt.receipt_id!r} ({act}) "
                f"request_id={req_id!r} != token request_id={tok_req_id!r}"
            )

    for ev in events:
        if ev.get("type") != "receipt":
            continue
        rid = str(ev.get("request_id") or "")
        rcpt_data = ReceiptEventData.model_validate(dict(ev.get("data") or {}))
        _verify_receipt_jti(rcpt_data, rid)

    if core_receipts is not None:
        for raw_cr in core_receipts:
            cr_model = ReceiptEventData.model_validate(dict(raw_cr))
            if cr_model.receipt_id not in checked_receipt_ids:
                _verify_receipt_jti(cr_model, None)

    # 3b. Catalog baseline vs four-eyes approval tracking & post-baseline drift check
    baseline_approvals: list[dict[str, Any]] = []
    four_eyes_approvals: list[dict[str, Any]] = []
    latest_baseline_by_agent: dict[str, tuple[str, str, int]] = {}
    latest_review_by_agent: dict[str, tuple[str, str, str, int]] = {}
    four_eyes_pairs_by_agent: dict[str, set[tuple[str, str]]] = {}
    four_eyes_seq_by_pair: dict[tuple[str, str, str], int] = {}

    for ev in events:
        etype = str(ev.get("type") or "")
        edata = dict(ev.get("data") or {})
        actor = dict(ev.get("actor") or {})
        actor_id = str(actor.get("id") or "")
        seq = int(ev.get("seq") or 0)
        ag_name = str(edata.get("agent") or "")
        c_sha = str(edata.get("card_sha") or "")
        i_dig = str(edata.get("image_digest") or "")

        if etype == "catalog_baseline_approved":
            if actor_id != "deployer":
                missing_approvals.append(
                    f"catalog_baseline_approved at seq={seq} has non-deployer actor {actor_id!r}"
                )
            baseline_approvals.append(
                {
                    "seq": seq,
                    "agent": ag_name,
                    "card_sha": c_sha,
                    "image_digest": i_dig,
                    "actor": actor_id,
                }
            )
            if ag_name:
                latest_baseline_by_agent[ag_name] = (c_sha, i_dig, seq)
        elif etype == "catalog_reviewed":
            if str(edata.get("decision") or "") == "approve" and ag_name:
                latest_review_by_agent[ag_name] = (actor_id, c_sha, i_dig, seq)
        elif etype == "catalog_second_approval":
            if str(edata.get("status") or "") == "approved" and ag_name:
                prior_rev = latest_review_by_agent.get(ag_name)
                if prior_rev is None:
                    missing_approvals.append(
                        f"catalog_second_approval for {ag_name!r} at seq={seq} lacks prior review"
                    )
                else:
                    rev_id, rev_sha, rev_dig, _ = prior_rev
                    if rev_id == actor_id:
                        missing_approvals.append(
                            f"catalog_second_approval for {ag_name!r} at seq={seq} "
                            f"approved by same person {actor_id!r}"
                        )
                    elif (rev_sha, rev_dig) != (c_sha, i_dig):
                        missing_approvals.append(
                            f"catalog_second_approval for {ag_name!r} at seq={seq} "
                            "card/digest mismatch with review"
                        )
                    else:
                        four_eyes_approvals.append(
                            {
                                "seq": seq,
                                "agent": ag_name,
                                "card_sha": c_sha,
                                "image_digest": i_dig,
                                "reviewer": rev_id,
                                "second_approver": actor_id,
                            }
                        )
                        four_eyes_pairs_by_agent.setdefault(ag_name, set()).add((c_sha, i_dig))
                        four_eyes_seq_by_pair[(ag_name, c_sha, i_dig)] = seq

    if catalog_entries:
        for entry in catalog_entries:
            cname = str(entry.get("name") or "")
            cstatus = str(entry.get("status") or "")
            csha = str(entry.get("card_sha") or "")
            cdig = str(entry.get("image_digest") or "")
            base_info = latest_baseline_by_agent.get(cname)
            fe_pairs = four_eyes_pairs_by_agent.get(cname, set())

            if base_info is not None:
                b_sha, b_dig, b_seq = base_info
                if (csha, cdig) != (b_sha, b_dig) and cstatus == "approved":
                    fe_seq = four_eyes_seq_by_pair.get((cname, csha, cdig), -1)
                    if fe_seq <= b_seq:
                        missing_approvals.append(
                            f"catalog agent {cname!r} changed card or digest after baseline "
                            "without four-eyes approval"
                        )
            elif cstatus == "approved" and (csha, cdig) not in fe_pairs:
                missing_approvals.append(
                    f"approved catalog agent {cname!r} lacks baseline or four-eyes approval"
                )

    # 4. Check 0 fields over-shared on outside calls
    vendor_allowed_by_name: dict[str, set[str]] = {}
    if catalog_entries:
        for entry in catalog_entries:
            if entry.get("kind") == "vendor":
                vname = str(entry.get("name") or "")
                scopes_map = dict(entry.get("approved_scopes") or {})
                union_fields: set[str] = set()
                for flist in scopes_map.values():
                    if isinstance(flist, list):
                        union_fields.update(str(f) for f in flist)
                if union_fields:
                    vendor_allowed_by_name[vname] = union_fields

    overshared_calls: list[str] = []
    for row in outside_calls:
        dest = str(row.get("destination") or "")
        fields = {str(f) for f in (row.get("field_names") or [])}
        rid = str(row.get("request_id") or "")
        if dest == "sms:phone_simulator":
            extra = fields - SMS_SIMULATOR_ALLOWED_FIELDS
            if extra:
                overshared_calls.append(
                    f"request {rid} -> {dest}: unapproved SMS fields {sorted(extra)}"
                )
            continue
        forbidden_hit = fields.intersection(FORBIDDEN_EGRESS_FIELDS)
        if forbidden_hit:
            overshared_calls.append(
                f"request {rid} -> {dest}: forbidden PII fields {sorted(forbidden_hit)}"
            )
            continue
        if dest in {"usps", "vendor:usps", "usps:address"}:
            extra = fields - USPS_ALLOWED_FIELDS
            if extra:
                overshared_calls.append(
                    f"request {rid} -> {dest}: unapproved fields {sorted(extra)}"
                )
        else:
            vkey = dest.removeprefix("vendor:")
            allowed = vendor_allowed_by_name.get(vkey, set(DEFAULT_VENDOR_ALLOWED_FIELDS))
            extra = fields - allowed
            if extra:
                overshared_calls.append(
                    f"request {rid} -> {dest}: fields outside approved_scopes {sorted(extra)}"
                )

    # 5. Check versions stamped on every event
    unstamped_events: list[int] = []
    for ev in events:
        ver = ev.get("versions")
        seq = int(ev.get("seq") or 0)
        if not isinstance(ver, dict):
            unstamped_events.append(seq)
            continue
        phash = str(ver.get("policy_hash") or "")
        malias = str(ver.get("model_alias") or "")
        mup = str(ver.get("model_upstream") or "")
        acards = ver.get("agent_cards")
        idigests = ver.get("image_digests")
        if (
            not phash
            or phash == "default"
            or not malias
            or not mup
            or not isinstance(acards, dict)
            or not isinstance(idigests, dict)
        ):
            unstamped_events.append(seq)

    versions_stamped = len(unstamped_events) == 0

    # 6. Security counters & model calls per servicing request
    blocked_bypasses = sum(1 for ev in events if ev.get("type") == "blocked_attempt")
    otp_lockouts = sum(1 for ev in events if ev.get("type") == "otp_locked")
    handoffs_opened = sum(
        1 for ev in events if ev.get("type") in {"handoff_opened", "fraud_case_opened"}
    )

    admin_only_types = {
        "catalog_registered",
        "catalog_baseline_approved",
        "catalog_reviewed",
        "catalog_sent_back",
        "catalog_second_approval",
        "catalog_suspended",
        "anchor_written",
    }
    servicing_req_ids: list[str] = []
    for rid, req_evs in events_by_req.items():
        if rid in {"req_deploy", "req_anchor", "req_system"}:
            continue
        if all(str(e.get("type") or "") in admin_only_types for e in req_evs):
            continue
        servicing_req_ids.append(rid)

    mc_counts: Counter[str] = Counter(str(mc.get("request_id") or "") for mc in model_calls)
    by_request_mc = {rid: mc_counts.get(rid, 0) for rid in servicing_req_ids}
    mc_vals = list(by_request_mc.values())
    model_calls_summary = {
        "total": len(model_calls),
        "servicing_requests": len(servicing_req_ids),
        "zero_call_requests": sum(1 for v in mc_vals if v == 0),
        "min": min(mc_vals) if mc_vals else 0,
        "max": max(mc_vals) if mc_vals else 0,
        "mean": round(sum(mc_vals) / len(mc_vals), 2) if mc_vals else 0.0,
        "by_request": by_request_mc,
    }

    outside_counts: Counter[str] = Counter(
        str(oc.get("request_id") or "") for oc in outside_calls
    )

    recent_requests: list[dict[str, Any]] = []
    for rid, req_events in events_by_req.items():
        if rid in {"req_deploy", "req_anchor", "req_system"}:
            continue
        if all(str(e.get("type") or "") in admin_only_types for e in req_events):
            continue
        etypes = [str(e.get("type") or "") for e in req_events]
        receipt_actions = [
            str((e.get("data") or {}).get("action") or "")
            for e in req_events
            if e.get("type") == "receipt"
        ]
        if receipt_actions:
            outcome = "completed"
        elif "otp_locked" in etypes:
            outcome = "otp_locked"
        elif "fraud_case_opened" in etypes or "handoff_opened" in etypes:
            outcome = "handed_off"
        elif "blocked_attempt" in etypes:
            outcome = "blocked"
        else:
            outcome = "recorded"

        recent_requests.append(
            {
                "request_id": rid,
                "conversation_id": str(req_events[0].get("conversation_id") or ""),
                "started_at": str(req_events[0].get("at") or ""),
                "event_count": len(req_events),
                "model_calls": mc_counts.get(rid, 0),
                "outside_calls": outside_counts.get(rid, 0),
                "receipts": receipt_actions,
                "blocked_attempts": sum(1 for t in etypes if t == "blocked_attempt"),
                "otp_locked": "otp_locked" in etypes,
                "outcome": outcome,
            }
        )
    recent_requests.sort(key=lambda r: str(r["started_at"]), reverse=True)

    passed = (
        chain_valid
        and anchors_valid
        and logs_agree
        and len(missing_approvals) == 0
        and len(overshared_calls) == 0
        and versions_stamped
    )
    total_checks = max(1, len(events))
    violations = (
        (0 if chain_valid else 1)
        + (0 if anchors_valid else 1)
        + len(discrepancies)
        + len(missing_approvals)
        + len(overshared_calls)
        + len(unstamped_events)
    )
    compliance_rate = 1.0 if passed else max(0.0, round(1.0 - (violations / total_checks), 4))

    return {
        "passed": passed,
        "compliance_rate": compliance_rate,
        "total_events": len(events),
        "total_requests": len(servicing_req_ids),
        "chain_valid": chain_valid,
        "chain_error": chain_error_str,
        "tampered_seq": tampered_seq,
        "anchors_valid": anchors_valid,
        "anchors_checked": int(anchor_res.get("anchors_checked", 0)),
        "anchor_error": anchor_res.get("error"),
        "logs_agree": logs_agree,
        "log_discrepancies": discrepancies,
        "missing_approvals_count": len(missing_approvals),
        "missing_approvals": missing_approvals,
        "baseline_approvals_count": len(baseline_approvals),
        "baseline_approvals": baseline_approvals,
        "four_eyes_approvals_count": len(four_eyes_approvals),
        "four_eyes_approvals": four_eyes_approvals,
        "overshared_fields_count": len(overshared_calls),
        "overshared_calls": overshared_calls,
        "versions_stamped": versions_stamped,
        "unstamped_events_count": len(unstamped_events),
        "blocked_bypasses": blocked_bypasses,
        "otp_lockouts": otp_lockouts,
        "handoffs_opened": handoffs_opened,
        "outside_calls_total": len(outside_calls),
        "model_calls_per_request": model_calls_summary,
        "recent_requests": recent_requests,
    }


def render_auditor_html(report: Mapping[str, Any]) -> str:
    """Render a standalone GM3 Light compliance scorecard HTML page (`--html`)."""
    passed = bool(report.get("passed"))
    status_label = "PASS — 100% COMPLIANT" if passed else "FAIL — DISCREPANCY DETECTED"
    status_bg = "#e6f4ea" if passed else "#fce8e6"
    status_fg = "#137333" if passed else "#c5221f"
    mc = dict(report.get("model_calls_per_request") or {})
    rows_html: list[str] = []
    for req in list(report.get("recent_requests") or []):
        rid = html.escape(str(req.get("request_id") or ""))
        outcome = html.escape(str(req.get("outcome") or ""))
        ev_n = int(req.get("event_count") or 0)
        mc_n = int(req.get("model_calls") or 0)
        oc_n = int(req.get("outside_calls") or 0)
        rcpts = html.escape(", ".join(req.get("receipts") or []) or "—")
        rows_html.append(
            f"<tr><td><code>{rid}</code></td><td>{outcome}</td>"
            f"<td>{ev_n}</td><td>{mc_n}</td><td>{oc_n}</td><td>{rcpts}</td></tr>"
        )
    table_body = "\n".join(rows_html) or "<tr><td colspan='6'>No requests recorded.</td></tr>"
    chain_lbl = "Valid" if report.get("chain_valid") else "TAMPERED"
    anchor_lbl = "OK" if report.get("anchors_valid") else "FAIL"
    logs_lbl = "100%" if report.get("logs_agree") else "MISMATCH"
    ver_lbl = "Yes" if report.get("versions_stamped") else "No"
    icon_svg = (
        "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
        "<rect width='32' height='32' rx='7' fill='%231a73e8'/>"
        "<path d='M8 22h16v2H8zm2-8h3v6h-3zm5 0h3v6h-3zm5 0h3v6h-3zM16 7l9 5H7z' "
        "fill='%23fff'/></svg>"
    )
    lines = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '  <meta charset="utf-8" />',
        "  <title>Springfield Savings — Auditor Scorecard</title>",
        f'  <link rel="icon" href="{icon_svg}" />',
        "  <style>",
        "    body { font-family: Inter, system-ui, sans-serif; background: #f8f9fa;",
        "      color: #202124; margin: 0; padding: 32px; font-variant-numeric: tabular-nums; }",
        "    .wrap { max-width: 980px; margin: 0 auto; }",
        "    .hdr { display: flex; justify-content: space-between; align-items: center;",
        "      margin-bottom: 24px; }",
        "    .badge { padding: 6px 14px; border-radius: 999px; font-weight: 600;",
        f"      font-size: 13px; background: {status_bg}; color: {status_fg}; }}",
        "    .grid { display: grid; grid-template-columns: repeat(4, 1fr);",
        "      gap: 14px; margin-bottom: 24px; }",
        "    .card { background: #ffffff; border: 1px solid #dadce0;",
        "      border-radius: 8px; padding: 16px; }",
        "    .lbl { font-size: 12px; color: #5f6368; margin-bottom: 6px; }",
        "    .val { font-size: 24px; font-weight: 600; }",
        "    table { width: 100%; border-collapse: collapse; background: #ffffff;",
        "      border: 1px solid #dadce0; border-radius: 8px; overflow: hidden;",
        "      font-size: 13px; }",
        "    th, td { text-align: left; padding: 10px 12px;",
        "      border-bottom: 1px solid #dadce0; }",
        "    th { background: #f1f3f4; color: #5f6368; font-weight: 600; }",
        "    code { font-family: monospace; font-size: 12px; }",
        "  </style>",
        "</head>",
        "<body>",
        '  <div class="wrap">',
        '    <div class="hdr">',
        "      <div>",
        '        <h1 style="margin:0;font-size:22px;">',
        "          Springfield Savings — Auditor Verification Scorecard",
        "        </h1>",
        '        <p style="margin:4px 0 0;color:#5f6368;font-size:13px;">',
        "          Hash chain, daily anchors, cross-log agreement, approval tokens, and scopes",
        "        </p>",
        "      </div>",
        f'      <span class="badge">{status_label}</span>',
        "    </div>",
        '    <div class="grid">',
        '      <div class="card"><div class="lbl">Hash Chain &amp; Signatures</div>'
        f'<div class="val">{chain_lbl} ({report.get("total_events", 0)})</div></div>',
        '      <div class="card"><div class="lbl">Daily Anchors Verified</div>'
        f'<div class="val">{report.get("anchors_checked", 0)} ({anchor_lbl})</div></div>',
        '      <div class="card"><div class="lbl">Cross-Log Agreement</div>'
        f'<div class="val">{logs_lbl}</div></div>',
        '      <div class="card"><div class="lbl">Actions Missing Approval</div>'
        f'<div class="val">{report.get("missing_approvals_count", 0)}</div></div>',
        '      <div class="card"><div class="lbl">Fields Over-Shared</div>'
        f'<div class="val">{report.get("overshared_fields_count", 0)}</div></div>',
        '      <div class="card"><div class="lbl">Blocked Bypasses / Lockouts</div>'
        f'<div class="val">{report.get("blocked_bypasses", 0)} / '
        f'{report.get("otp_lockouts", 0)}</div></div>',
        '      <div class="card"><div class="lbl">Versions Stamped</div>'
        f'<div class="val">{ver_lbl}</div></div>',
        '      <div class="card"><div class="lbl">Model Calls / Request</div>'
        f'<div class="val">{mc.get("min", 0)}-{mc.get("max", 0)} '
        f'(avg {mc.get("mean", 0.0)})</div></div>',
        "    </div>",
        "    <table>",
        "      <thead>",
        "        <tr><th>Request ID</th><th>Outcome</th><th>Events</th>"
        "<th>Model Calls</th><th>Outside Calls</th><th>Receipts</th></tr>",
        "      </thead>",
        "      <tbody>",
        f"        {table_body}",
        "      </tbody>",
        "    </table>",
        "  </div>",
        "</body>",
        "</html>",
    ]
    return "\n".join(lines) + "\n"
