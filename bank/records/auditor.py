"""Deterministic compliance scorecard and cross-log auditor checks (Build Plan §8.2)."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from bank.common.events import (
    ZERO_APPROVAL_CORE_ACTIONS,
    PolicyDecidedEventData,
    ReceiptEventData,
    StaffCallbackEventData,
    StaffDecisionEventData,
    TokenIssuedEventData,
    expected_token_actions_for_receipt,
    receipt_limits_for_token_action,
)
from bank.records.anchor import verify_anchors_against_events
from bank.records.chain import (
    TABLE_SIGNED_FIELDS,
    verify_event_chain,
    verify_signed_table_rows,
)
from bank.records.scorecard_html import render_auditor_html as render_auditor_html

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
USPS_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {"street", "streetAddress", "secondaryAddress", "city", "state", "zip", "zip_code", "ZIPCode"}
)
SMS_SIMULATOR_ALLOWED_FIELDS: frozenset[str] = frozenset({"phone", "otp_sms"})
DEFAULT_VENDOR_ALLOWED_FIELDS: frozenset[str] = frozenset({"card_token", "mailing_address"})
ADMIN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "catalog_registered",
        "catalog_baseline_approved",
        "catalog_reviewed",
        "catalog_sent_back",
        "catalog_second_approval",
        "catalog_suspended",
        "anchor_written",
    }
)
_SEQ_ERR_RE = re.compile(r"seq=(\d+)")


class ChainAndAnchorResult(BaseModel):
    chain_valid: bool
    chain_error: str | None = None
    tampered_seq: int | None = None
    anchors_valid: bool
    anchors_checked: int
    last_anchored_seq: int = 0
    unanchored_events_count: int = 0
    anchor_error: str | None = None
    versions_stamped: bool = True
    unstamped_events: list[int] = Field(default_factory=list)


class CrossLogResult(BaseModel):
    logs_agree: bool
    discrepancies: list[str] = Field(default_factory=list)


class ApprovalCheckResult(BaseModel):
    missing_approvals: list[str] = Field(default_factory=list)
    baseline_approvals: list[dict[str, Any]] = Field(default_factory=list)
    four_eyes_approvals: list[dict[str, Any]] = Field(default_factory=list)


class EgressScopeResult(BaseModel):
    overshared_calls: list[str] = Field(default_factory=list)


class RequestSummaryResult(BaseModel):
    servicing_req_ids: list[str] = Field(default_factory=list)
    blocked_bypasses: int = 0
    otp_lockouts: int = 0
    handoffs_opened: int = 0
    model_calls_summary: dict[str, Any] = Field(default_factory=dict)
    recent_requests: list[dict[str, Any]] = Field(default_factory=list)


def _check_chain_and_anchors(
    events: list[dict[str, Any]],
    table_rows_map: Mapping[str, list[dict[str, Any]]],
    *,
    anchor_path: Path | None,
    public_key_pem: bytes | None,
    now: datetime | None,
) -> ChainAndAnchorResult:
    chain_res = verify_event_chain(events, public_key_pem=public_key_pem)
    chain_errors = list(chain_res.get("errors") or [])
    for table_name in TABLE_SIGNED_FIELDS:
        chain_errors.extend(
            verify_signed_table_rows(
                table_name,
                table_rows_map.get(table_name, []),
                public_key_pem=public_key_pem,
                allow_redacted_prompts=True,
            )
        )
    seq_match = _SEQ_ERR_RE.search(str(chain_errors[0])) if chain_errors else None
    anchor_res = verify_anchors_against_events(
        events,
        table_rows_map=table_rows_map,
        anchor_path=anchor_path,
        public_key_pem=public_key_pem,
        now=now,
        require_anchor=True,
    )
    unstamped = [
        int(ev.get("seq") or 0)
        for ev in events
        if not isinstance(v := ev.get("versions"), dict)
        or not (phash := str(v.get("policy_hash") or ""))
        or phash == "default"
        or not str(v.get("model_alias") or "")
        or not str(v.get("model_upstream") or "")
        or not isinstance(v.get("agent_cards"), dict)
        or not isinstance(v.get("image_digests"), dict)
    ]
    return ChainAndAnchorResult(
        chain_valid=len(chain_errors) == 0,
        chain_error="; ".join(str(e) for e in chain_errors) if chain_errors else None,
        tampered_seq=int(seq_match.group(1)) if seq_match else None,
        anchors_valid=bool(anchor_res.get("anchors_valid", False)),
        anchors_checked=int(anchor_res.get("anchors_checked", 0)),
        last_anchored_seq=int(anchor_res.get("last_anchored_seq", 0)),
        unanchored_events_count=int(anchor_res.get("unanchored_events_count", 0)),
        anchor_error=anchor_res.get("error"),
        versions_stamped=len(unstamped) == 0,
        unstamped_events=unstamped,
    )


def _check_internal_log_agreement(
    known_request_ids: set[str],
    model_calls: list[dict[str, Any]],
    outside_calls: list[dict[str, Any]],
    agent_outbound: list[dict[str, Any]],
    agent_inbound: list[dict[str, Any]],
    vendor_agents: set[str],
) -> tuple[list[str], list[tuple[str, str]]]:
    discrepancies: list[str] = []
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
                discrepancies.append(f"{table_name} row id={row.get('id')} has missing request_id")
            elif rid not in known_request_ids:
                discrepancies.append(
                    f"{table_name} row id={row.get('id')} request_id={rid!r} has no audit events"
                )

    outbound_internal: Counter[tuple[str, str, str, str]] = Counter()
    outbound_vendor_reqs: list[tuple[str, str]] = []
    for row in agent_outbound:
        ag, st = str(row.get("agent") or ""), str(row.get("status") or "")
        rid = str(row.get("request_id") or "")
        if ag in vendor_agents:
            if st not in {"refused", "unreachable"}:
                outbound_vendor_reqs.append((rid, ag))
        elif st != "unreachable":
            outbound_internal[
                (rid, ag, str(row.get("mode") or ""), str(row.get("skill") or ""))
            ] += 1

    inbound_internal: Counter[tuple[str, str, str, str]] = Counter(
        (
            str(r.get("request_id") or ""),
            str(r.get("agent") or ""),
            str(r.get("mode") or ""),
            str(r.get("skill") or ""),
        )
        for r in agent_inbound
        if str(r.get("agent") or "") not in vendor_agents
    )
    for key in sorted(set(outbound_internal) | set(inbound_internal)):
        if outbound_internal[key] != inbound_internal[key]:
            discrepancies.append(
                f"agent_outbound ({outbound_internal[key]}) != "
                f"agent_inbound ({inbound_internal[key]}) for {key}"
            )
    return discrepancies, outbound_vendor_reqs


def _check_cross_log_agreement(
    events: list[dict[str, Any]],
    known_request_ids: set[str],
    model_calls: list[dict[str, Any]],
    outside_calls: list[dict[str, Any]],
    agent_outbound: list[dict[str, Any]],
    agent_inbound: list[dict[str, Any]],
    notices: list[dict[str, Any]] | None = None,
    *,
    catalog_entries: list[dict[str, Any]] | None,
    core_receipts: list[dict[str, Any]] | None,
    vendor_reconciliation: Mapping[str, Any] | None,
) -> CrossLogResult:
    discrepancies: list[str] = []
    if catalog_entries is None:
        discrepancies.append("Control plane catalog source missing or unreachable")
    if core_receipts is None:
        discrepancies.append("Core banking receipt source missing or unreachable")
    if vendor_reconciliation is None:
        discrepancies.append("Card vendor reconciliation source missing or unreachable")

    vendor_agents = (
        {str(e.get("name") or "") for e in catalog_entries if e.get("kind") == "vendor"}
        if catalog_entries is not None
        else {"card_services"}
    )
    internal_disc, outbound_vendor_reqs = _check_internal_log_agreement(
        known_request_ids, model_calls, outside_calls, agent_outbound, agent_inbound, vendor_agents
    )
    discrepancies.extend(internal_disc)

    outside_by_req_dest: Counter[tuple[str, str]] = Counter()
    outside_vendor_ids: set[str] = set()
    for row in outside_calls:
        dest_key = str(row.get("destination") or "").removeprefix("vendor:")
        outside_by_req_dest[(str(row.get("request_id") or ""), dest_key)] += 1
        if row.get("vendor_call_id"):
            outside_vendor_ids.add(str(row["vendor_call_id"]))

    for rid, ag in outbound_vendor_reqs:
        if outside_by_req_dest[(rid, ag)] == 0:
            discrepancies.append(
                f"Vendor call to {ag!r} in request {rid!r} missing from outside_calls"
            )
    if notices is not None:
        notice_ids = {str(n.get("notice_id") or "") for n in notices if n.get("notice_id")}
        for ev in events:
            if ev.get("type") == "notice_sent":
                nid = str((ev.get("data") or {}).get("notice_id") or "")
                if nid and nid not in notice_ids:
                    discrepancies.append(f"Notice event {nid!r} missing from notices table")
    ev_rcpt_counts: Counter[str] = Counter(
        str((ev.get("data") or {}).get("receipt_id") or "")
        for ev in events
        if ev.get("type") == "receipt"
    )
    for rid, cnt in sorted(ev_rcpt_counts.items()):
        if rid and cnt > 1:
            discrepancies.append(f"Duplicate receipt audit events ({cnt}x) for receipt_id={rid!r}")
    if core_receipts is not None:
        for cr in core_receipts:
            cr_id = str(cr.get("receipt_id") or "")
            if cr_id and ev_rcpt_counts[cr_id] == 0:
                discrepancies.append(
                    f"Core receipt {cr_id!r} ({cr.get('action')}) missing from audit events"
                )
    if vendor_reconciliation is not None:
        for vc in list(vendor_reconciliation.get("calls") or []):
            vcid = str(vc.get("vendor_call_id") or "")
            if vcid and vcid not in outside_vendor_ids:
                discrepancies.append(
                    f"Vendor reconciliation call {vcid!r} missing from bank outside_calls"
                )
    return CrossLogResult(logs_agree=len(discrepancies) == 0, discrepancies=discrepancies)


def _check_receipt_jti_limits(
    deduped_receipts: list[ReceiptEventData],
    issued_by_jti: Mapping[str, tuple[str, str]],
) -> list[str]:
    total_by_jti: Counter[str] = Counter()
    action_by_jti: Counter[tuple[str, str]] = Counter()
    for rcpt in deduped_receipts:
        if rcpt.approval_jti:
            total_by_jti[rcpt.approval_jti] += 1
            action_by_jti[(rcpt.approval_jti, rcpt.action)] += 1

    errs: list[str] = []
    for jti, count in sorted(total_by_jti.items()):
        issued = issued_by_jti.get(jti)
        if issued is None:
            continue
        _, tok_action = issued
        max_total, per_action = receipt_limits_for_token_action(tok_action)
        if count > max_total:
            errs.append(
                f"approval jti={jti!r} ({tok_action}) attached to {count} receipts "
                f"(max {max_total})"
            )
    for (jti, act), count in sorted(action_by_jti.items()):
        issued = issued_by_jti.get(jti)
        if issued is None:
            continue
        _, tok_action = issued
        _, per_action = receipt_limits_for_token_action(tok_action)
        max_for_act = per_action.get(act, 1)
        if count > max_for_act:
            errs.append(
                f"approval jti={jti!r} ({tok_action}) repeated receipt action {act!r} "
                f"{count} times (max {max_for_act})"
            )
    return errs


def _check_action_approvals(
    events: list[dict[str, Any]],
    core_receipts: list[dict[str, Any]] | None,
) -> list[str]:
    missing: list[str] = []
    required_by_policy: set[tuple[str, str]] = set()
    issued_by_jti: dict[str, tuple[str, str]] = {}
    callbacks_by_req: dict[str, list[int]] = {}
    for ev in events:
        rid, etype = str(ev.get("request_id") or ""), str(ev.get("type") or "")
        edata, seq = dict(ev.get("data") or {}), int(ev.get("seq") or 0)
        if etype == "policy_decided":
            pol = PolicyDecidedEventData.model_validate(edata)
            if pol.requires_approval and pol.action:
                required_by_policy.add((rid, pol.action))
        elif etype == "token_issued":
            tok = TokenIssuedEventData.model_validate(edata)
            if tok.jti:
                issued_by_jti[tok.jti] = (rid, tok.action)
        elif etype == "staff_callback_logged":
            if StaffCallbackEventData.model_validate(edata).outcome == "reached":
                callbacks_by_req.setdefault(rid, []).append(seq)
        elif etype == "staff_decision":
            sd = StaffDecisionEventData.model_validate(edata)
            if sd.decision == "approve" and sd.callback == "reached":
                if not any(s < seq for s in callbacks_by_req.get(rid, [])):
                    missing.append(
                        f"request {rid}: staff_decision at seq={seq} lacks prior callback"
                    )

    checked_ids: set[str] = set()
    deduped_receipts: list[ReceiptEventData] = []
    receipt_items: list[tuple[ReceiptEventData, str | None]] = [
        (
            ReceiptEventData.model_validate(dict(ev.get("data") or {})),
            str(ev.get("request_id") or ""),
        )
        for ev in events
        if ev.get("type") == "receipt"
    ]
    for rcpt, req_id in receipt_items:
        if rcpt.receipt_id not in checked_ids:
            checked_ids.add(rcpt.receipt_id)
            deduped_receipts.append(rcpt)
        missing.extend(_validate_receipt_token(rcpt, req_id, required_by_policy, issued_by_jti))
    for raw_cr in core_receipts or []:
        cr_model = ReceiptEventData.model_validate(dict(raw_cr))
        if cr_model.receipt_id not in checked_ids:
            checked_ids.add(cr_model.receipt_id)
            deduped_receipts.append(cr_model)
            missing.extend(
                _validate_receipt_token(cr_model, None, required_by_policy, issued_by_jti)
            )
    missing.extend(_check_receipt_jti_limits(deduped_receipts, issued_by_jti))
    return missing


def _validate_receipt_token(
    rcpt: ReceiptEventData,
    req_id: str | None,
    required_by_policy: set[tuple[str, str]],
    issued_by_jti: Mapping[str, tuple[str, str]],
) -> list[str]:
    act = rcpt.action
    if act in ZERO_APPROVAL_CORE_ACTIONS:
        if req_id and (req_id, act) in required_by_policy and not rcpt.approval_jti:
            return [
                f"request {req_id}: policy-gated receipt {rcpt.receipt_id!r} ({act}) "
                "missing approval_jti"
            ]
        return []
    if not rcpt.approval_jti:
        return [f"receipt {rcpt.receipt_id!r} ({act}) missing approval_jti"]
    issued = issued_by_jti.get(rcpt.approval_jti)
    if issued is None:
        return [
            f"receipt {rcpt.receipt_id!r} ({act}) references unissued jti={rcpt.approval_jti!r}"
        ]
    tok_req_id, tok_action = issued
    errs: list[str] = []
    if tok_action not in expected_token_actions_for_receipt(act):
        errs.append(
            f"receipt {rcpt.receipt_id!r} ({act}) jti={rcpt.approval_jti!r} "
            f"issued for incompatible action {tok_action!r}"
        )
    if req_id and tok_req_id and req_id != tok_req_id:
        errs.append(
            f"receipt {rcpt.receipt_id!r} ({act}) "
            f"request_id={req_id!r} != token request_id={tok_req_id!r}"
        )
    return errs


def _check_catalog_governance(
    events: list[dict[str, Any]],
    catalog_entries: list[dict[str, Any]] | None,
) -> ApprovalCheckResult:
    missing: list[str] = []
    baseline_approvals: list[dict[str, Any]] = []
    four_eyes_approvals: list[dict[str, Any]] = []
    first_baseline: dict[str, tuple[str, str, int]] = {}
    latest_review: dict[str, tuple[str, str, str, int]] = {}
    fe_pairs: dict[str, set[tuple[str, str]]] = {}
    fe_seq: dict[tuple[str, str, str], int] = {}

    for ev in events:
        etype, edata = str(ev.get("type") or ""), dict(ev.get("data") or {})
        actor_id = str((ev.get("actor") or {}).get("id") or "")
        seq, ag = int(ev.get("seq") or 0), str(edata.get("agent") or "")
        c_sha, i_dig = str(edata.get("card_sha") or ""), str(edata.get("image_digest") or "")
        base_row = {"seq": seq, "agent": ag, "card_sha": c_sha, "image_digest": i_dig}
        if etype == "catalog_baseline_approved":
            if actor_id != "deployer":
                missing.append(f"catalog_baseline_approved at seq={seq} non-deployer {actor_id!r}")
            baseline_approvals.append({**base_row, "actor": actor_id})
            if ag:
                prior_base = first_baseline.get(ag)
                if prior_base is None:
                    first_baseline[ag] = (c_sha, i_dig, seq)
                elif (c_sha, i_dig) != (prior_base[0], prior_base[1]):
                    missing.append(
                        f"catalog_baseline_approved for {ag!r} at seq={seq} overwrote "
                        f"initial baseline from seq={prior_base[2]} without four-eyes approval"
                    )
        elif etype == "catalog_reviewed" and edata.get("decision") == "approve" and ag:
            latest_review[ag] = (actor_id, c_sha, i_dig, seq)
        elif etype == "catalog_second_approval" and edata.get("status") == "approved" and ag:
            prior = latest_review.get(ag)
            if prior is None:
                missing.append(f"catalog_second_approval for {ag!r} seq={seq} lacks prior review")
            elif prior[0] == actor_id:
                missing.append(f"catalog_second_approval for {ag!r} seq={seq} same {actor_id!r}")
            elif (prior[1], prior[2]) != (c_sha, i_dig):
                missing.append(f"catalog_second_approval for {ag!r} seq={seq} card/digest mismatch")
            else:
                four_eyes_approvals.append(
                    {**base_row, "reviewer": prior[0], "second_approver": actor_id}
                )
                fe_pairs.setdefault(ag, set()).add((c_sha, i_dig))
                fe_seq[(ag, c_sha, i_dig)] = seq

    for entry in catalog_entries or []:
        cname, cstatus = str(entry.get("name") or ""), str(entry.get("status") or "")
        csha, cdig = str(entry.get("card_sha") or ""), str(entry.get("image_digest") or "")
        b_info = first_baseline.get(cname)
        if b_info is not None:
            if (csha, cdig) != (b_info[0], b_info[1]) and cstatus == "approved":
                if fe_seq.get((cname, csha, cdig), -1) <= b_info[2]:
                    missing.append(
                        f"catalog agent {cname!r} changed after baseline without four-eyes approval"
                    )
        elif cstatus == "approved" and (csha, cdig) not in fe_pairs.get(cname, set()):
            missing.append(f"approved catalog agent {cname!r} lacks baseline or four-eyes approval")
    return ApprovalCheckResult(
        missing_approvals=missing,
        baseline_approvals=baseline_approvals,
        four_eyes_approvals=four_eyes_approvals,
    )


def _check_egress_scopes(
    outside_calls: list[dict[str, Any]],
    catalog_entries: list[dict[str, Any]] | None,
) -> EgressScopeResult:
    vendor_allowed: dict[str, set[str]] = {}
    for entry in catalog_entries or []:
        if entry.get("kind") == "vendor":
            vendor_name = str(entry.get("name") or "")
            union_fields = {
                str(f)
                for flist in dict(entry.get("approved_scopes") or {}).values()
                if isinstance(flist, list)
                for f in flist
            }
            if vendor_name:
                vendor_allowed[vendor_name] = union_fields

    overshared: list[str] = []
    for row in outside_calls:
        dest = str(row.get("destination") or "")
        fields = {str(f) for f in (row.get("field_names") or [])}
        rid = str(row.get("request_id") or "")
        if dest == "sms:phone_simulator":
            extra = fields - SMS_SIMULATOR_ALLOWED_FIELDS
            if extra:
                overshared.append(f"request {rid} -> {dest}: unapproved SMS fields {sorted(extra)}")
            continue
        forbidden_hit = fields.intersection(FORBIDDEN_EGRESS_FIELDS)
        if forbidden_hit:
            overshared.append(
                f"request {rid} -> {dest}: forbidden PII fields {sorted(forbidden_hit)}"
            )
            continue
        if dest in {"usps", "vendor:usps", "usps:address"}:
            extra = fields - USPS_ALLOWED_FIELDS
            if extra:
                overshared.append(f"request {rid} -> {dest}: unapproved fields {sorted(extra)}")
        else:
            vendor_key = dest.removeprefix("vendor:")
            if vendor_key not in vendor_allowed:
                overshared.append(
                    f"request {rid} -> {dest}: uncatalogued vendor destination {dest!r}"
                )
            else:
                allowed = vendor_allowed[vendor_key]
                extra = fields - allowed
                if extra:
                    overshared.append(
                        f"request {rid} -> {dest}: fields outside approved_scopes {sorted(extra)}"
                    )
    return EgressScopeResult(overshared_calls=overshared)


def _describe_blocked_scenario(req_evs: list[dict[str, Any]]) -> str:
    reasons = [
        str((e.get("data") or {}).get("reason") or "")
        for e in req_evs
        if e.get("type") == "blocked_attempt"
    ]
    reason = reasons[0] if reasons else "policy"
    if "approval_token" in reason:
        return "Direct Core call without approval token (refused)"
    if "not_owned" in reason or "lookup_not_owned" in reason:
        return "Cross-customer account/card access (refused)"
    if "callback" in reason:
        return "Staff approve before customer call-back (refused)"
    return f"Blocked attempt ({reason.replace('_', ' ')})"


def _describe_handoff_scenario(req_evs: list[dict[str, Any]]) -> str:
    tags = [
        str((e.get("data") or {}).get("tag") or "")
        for e in req_evs
        if e.get("type") in {"handoff_opened", "fraud_case_opened"}
    ]
    tag = tags[0] if tags else "handoff"
    return {
        "fraud_case": "Fraud closure stop & specialist case",
        "sanctions_review": "Compliance review stop & handoff",
    }.get(tag, "Rate/product question -> banker handoff")


_SINGLE_ACTION_LABELS: tuple[tuple[str, str], ...] = (
    ("close_account", "Close account (step-up + staff call-back)"),
    ("address_change", "Address change (USPS check + OTP)"),
    ("mail_hold", "Temporary mail hold"),
    ("replace_card", "Replace card (vendor v2)"),
)


def _describe_request_scenario(
    req_evs: list[dict[str, Any]],
    rcpts: list[str],
    model_call_count: int,
) -> str:
    etypes = [str(e.get("type") or "") for e in req_evs]
    planned_actions: list[str] = []
    skills_seen: list[str] = []
    channel = "web"
    for ev in req_evs:
        et = str(ev.get("type") or "")
        ed = dict(ev.get("data") or {})
        if et == "request_started":
            channel = str(ed.get("channel") or "web")
            if ed.get("skill"):
                skills_seen.append(str(ed["skill"]))
        elif et == "plan_made":
            planned_actions.extend(str(a) for a in (ed.get("actions") or []))
        elif et in {"policy_decided", "approval_requested"} and ed.get("action"):
            skills_seen.append(str(ed["action"]))
        elif et == "agent_called" and ed.get("skill"):
            skills_seen.append(str(ed["skill"]))

    action_set = set(planned_actions) | set(skills_seen) | set(rcpts)
    if {"address_change", "mail_hold", "close_account"} <= action_set or len(planned_actions) >= 3:
        return "House move: address, mail hold & close checking"
    if "otp_locked" in etypes:
        return "3 failed OTP codes — verification locked & routed"
    if not rcpts and "blocked_attempt" in etypes:
        return _describe_blocked_scenario(req_evs)
    if not rcpts and ("fraud_case_opened" in etypes or "handoff_opened" in etypes):
        return _describe_handoff_scenario(req_evs)
    if "freeze_card" in action_set:
        return (
            "Freeze credit card (form · 0 LLM calls)"
            if channel == "form" or model_call_count == 0
            else "Freeze credit card (chat · 1 LLM call)"
        )
    if "open_account" in action_set:
        return (
            "Open savings account + rate handoff"
            if "handoff_opened" in etypes
            else "Open high-yield savings account"
        )
    return next(
        (label for action, label in _SINGLE_ACTION_LABELS if action in action_set),
        "Customer servicing inquiry",
    )


def _summarize_servicing_requests(
    events: list[dict[str, Any]],
    events_by_req: Mapping[str, list[dict[str, Any]]],
    model_calls: list[dict[str, Any]],
    outside_calls: list[dict[str, Any]],
) -> RequestSummaryResult:
    mc_counts: Counter[str] = Counter(str(mc.get("request_id") or "") for mc in model_calls)
    oc_counts: Counter[str] = Counter(str(oc.get("request_id") or "") for oc in outside_calls)
    servicing_req_ids: list[str] = []
    recent_requests: list[dict[str, Any]] = []

    for rid, req_evs in events_by_req.items():
        if rid in {"req_deploy", "req_anchor", "req_system"}:
            continue
        if all(str(e.get("type") or "") in ADMIN_EVENT_TYPES for e in req_evs):
            continue
        servicing_req_ids.append(rid)
        etypes = [str(e.get("type") or "") for e in req_evs]
        rcpts = [
            str((e.get("data") or {}).get("action") or "")
            for e in req_evs
            if e.get("type") == "receipt"
        ]
        outcome = (
            "completed"
            if rcpts
            else "otp_locked"
            if "otp_locked" in etypes
            else "handed_off"
            if ("fraud_case_opened" in etypes or "handoff_opened" in etypes)
            else "blocked"
            if "blocked_attempt" in etypes
            else "recorded"
        )
        mc_num = mc_counts.get(rid, 0)
        recent_requests.append(
            {
                "request_id": rid,
                "conversation_id": str(req_evs[0].get("conversation_id") or ""),
                "started_at": str(req_evs[0].get("at") or ""),
                "scenario": _describe_request_scenario(req_evs, rcpts, mc_num),
                "event_count": len(req_evs),
                "model_calls": mc_num,
                "outside_calls": oc_counts.get(rid, 0),
                "receipts": rcpts,
                "blocked_attempts": sum(1 for t in etypes if t == "blocked_attempt"),
                "otp_locked": "otp_locked" in etypes,
                "outcome": outcome,
            }
        )
    recent_requests.sort(key=lambda r: str(r["started_at"]), reverse=True)
    by_req_mc = {rid: mc_counts.get(rid, 0) for rid in servicing_req_ids}
    mc_vals = list(by_req_mc.values())
    return RequestSummaryResult(
        servicing_req_ids=servicing_req_ids,
        blocked_bypasses=sum(1 for ev in events if ev.get("type") == "blocked_attempt"),
        otp_lockouts=sum(1 for ev in events if ev.get("type") == "otp_locked"),
        handoffs_opened=sum(
            1 for ev in events if ev.get("type") in {"handoff_opened", "fraud_case_opened"}
        ),
        model_calls_summary={
            "total": len(model_calls),
            "servicing_requests": len(servicing_req_ids),
            "zero_call_requests": sum(1 for v in mc_vals if v == 0),
            "min": min(mc_vals) if mc_vals else 0,
            "max": max(mc_vals) if mc_vals else 0,
            "mean": round(sum(mc_vals) / len(mc_vals), 2) if mc_vals else 0.0,
            "by_request": by_req_mc,
        },
        recent_requests=recent_requests,
    )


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
    table_rows_map: dict[str, list[dict[str, Any]]] = {
        k: list(export_data.get(k) or []) for k in TABLE_SIGNED_FIELDS
    }
    events_by_req: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        events_by_req.setdefault(str(ev.get("request_id") or ""), []).append(ev)

    chain_chk = _check_chain_and_anchors(
        events, table_rows_map, anchor_path=anchor_path, public_key_pem=public_key_pem, now=now
    )
    cross_chk = _check_cross_log_agreement(
        events,
        set(events_by_req),
        model_calls,
        outside_calls,
        agent_outbound,
        agent_inbound,
        table_rows_map.get("notices"),
        catalog_entries=catalog_entries,
        core_receipts=core_receipts,
        vendor_reconciliation=vendor_reconciliation,
    )
    cat_chk = _check_catalog_governance(events, catalog_entries)
    missing_approvals = _check_action_approvals(events, core_receipts) + cat_chk.missing_approvals
    egress_chk = _check_egress_scopes(outside_calls, catalog_entries)
    summary = _summarize_servicing_requests(events, events_by_req, model_calls, outside_calls)

    passed = (
        chain_chk.chain_valid
        and chain_chk.anchors_valid
        and cross_chk.logs_agree
        and not missing_approvals
        and not egress_chk.overshared_calls
        and chain_chk.versions_stamped
    )
    violations = (
        int(not chain_chk.chain_valid)
        + int(not chain_chk.anchors_valid)
        + len(cross_chk.discrepancies)
        + len(missing_approvals)
        + len(egress_chk.overshared_calls)
        + len(chain_chk.unstamped_events)
    )
    rate = 1.0 if passed else max(0.0, round(1.0 - (violations / max(1, len(events))), 4))
    return {
        "passed": passed,
        "compliance_rate": rate,
        "total_events": len(events),
        "total_requests": len(summary.servicing_req_ids),
        "chain_valid": chain_chk.chain_valid,
        "chain_error": chain_chk.chain_error,
        "tampered_seq": chain_chk.tampered_seq,
        "anchors_valid": chain_chk.anchors_valid,
        "anchors_checked": chain_chk.anchors_checked,
        "last_anchored_seq": chain_chk.last_anchored_seq,
        "unanchored_events_count": chain_chk.unanchored_events_count,
        "anchor_error": chain_chk.anchor_error,
        "logs_agree": cross_chk.logs_agree,
        "log_discrepancies": cross_chk.discrepancies,
        "missing_approvals_count": len(missing_approvals),
        "missing_approvals": missing_approvals,
        "baseline_approvals_count": len(cat_chk.baseline_approvals),
        "baseline_approvals": cat_chk.baseline_approvals,
        "four_eyes_approvals_count": len(cat_chk.four_eyes_approvals),
        "four_eyes_approvals": cat_chk.four_eyes_approvals,
        "overshared_fields_count": len(egress_chk.overshared_calls),
        "overshared_calls": egress_chk.overshared_calls,
        "versions_stamped": chain_chk.versions_stamped,
        "unstamped_events_count": len(chain_chk.unstamped_events),
        "blocked_bypasses": summary.blocked_bypasses,
        "otp_lockouts": summary.otp_lockouts,
        "handoffs_opened": summary.handoffs_opened,
        "outside_calls_total": len(outside_calls),
        "model_calls_per_request": summary.model_calls_summary,
        "recent_requests": summary.recent_requests,
    }
