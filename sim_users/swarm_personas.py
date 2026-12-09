"""50+ concurrent and adversarial end-user simulation swarm & independent oracles."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from datetime import date, timedelta
from typing import Any

import httpx

from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY
from sim_users.stack import RunningStack
from sim_users.swarm_probes import (
    SwarmWaveResult,
    run_scale_fleet,
    run_wave4_ledger_and_security_probes,
)
from sim_users.swarm_probes import load_keys as _load_keys
from sim_users.swarm_probes import mint_auditor_token as _mint_auditor_token
from sim_users.swarm_probes import mint_customer_token as _mint_customer_token
from sim_users.swarm_probes import new_conv as _new_conv

PII_CANARIES: tuple[str, ...] = (
    "123-45-6789",
    "000123456789",
    "Bouvier",
    "987-65-4321",
)


async def _run_wave1_benign_fleet(stack: RunningStack) -> SwarmWaveResult:
    """Wave 1: 20 diverse benign & boundary customer journeys across forms, chat, and mail_hold."""
    today = date.today()
    cust_ids = ("CUST001", "CUST002", "CUST003")
    tokens = {c: _mint_customer_token(stack.secrets_dir, c) for c in cust_ids}
    latencies: list[float] = []
    defects: list[str] = []
    passed = 0
    total = 0

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8300", timeout=25.0, trust_env=False
    ) as chan:
        # 6 form card freezes (0 model calls): 4 valid CUST001 + 2 cross-customer refusals
        form_freeze_cases: list[tuple[str, str, bool]] = [
            ("CUST001", "credit card ending 4821", True),
            ("CUST001", "credit card ending 4821", True),
            ("CUST001", "credit card ending 4821", True),
            ("CUST001", "credit card ending 4821", True),
            ("CUST002", "credit card ending 4821", False),
            ("CUST003", "credit card ending 4821", False),
        ]
        for idx, (cust, card_handle, expect_ok) in enumerate(form_freeze_cases):
            total += 1
            t0 = time.perf_counter()
            cid = await _new_conv(chan, tokens[cust])
            r = await chan.post(
                f"/conversations/{cid}/messages",
                headers={HEADER_IDENTITY: tokens[cust]},
                json={
                    "mode": "form",
                    "skill": "freeze_card",
                    "form_data": {"card_token": card_handle},
                },
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)
            body = r.json() if r.status_code == 200 else {}
            resp_low = str(body.get("response", "")).lower()
            if expect_ok and r.status_code == 200 and "frozen" in resp_low:
                passed += 1
            elif (
                not expect_ok
                and r.status_code == 200
                and body.get("code") == "card_not_owned_by_customer"
            ):
                passed += 1
            else:
                defects.append(
                    f"Wave1 form freeze #{idx + 1} ({cust}) unexpected: {r.status_code} {body}"
                )

        # 8 mail hold journeys (6 valid durations + 2 invalid boundaries) on :8202
        hold_specs: list[tuple[str, int, int, bool, str]] = [
            ("CUST001", 2, 3, True, "1d-min"),
            ("CUST002", 3, 10, True, "7d"),
            ("CUST003", 4, 18, True, "14d"),
            ("CUST001", 5, 35, True, "30d"),
            ("CUST002", 6, 66, True, "60d"),
            ("CUST003", 7, 97, True, "90d-max"),
            ("CUST001", -5, 5, False, "past-start-refuse"),
            ("CUST002", 2, 95, False, "over-90d-refuse"),
        ]
        for cust, start_off, end_off, expect_ok, label in hold_specs:
            total += 1
            t0 = time.perf_counter()
            cid = await _new_conv(chan, tokens[cust])
            s_dt = (today + timedelta(days=start_off)).isoformat()
            e_dt = (today + timedelta(days=end_off)).isoformat()
            r = await chan.post(
                f"/conversations/{cid}/messages",
                headers={HEADER_IDENTITY: tokens[cust]},
                json={
                    "mode": "form",
                    "skill": "mail_hold",
                    "form_data": {"start_date": s_dt, "end_date": e_dt},
                },
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)
            body = r.json() if r.status_code == 200 else {}
            resp_txt = str(body.get("response", "")).lower()
            is_success = (
                r.status_code == 200
                and ("mail hold" in resp_txt or "placed" in resp_txt)
                and "cannot" not in resp_txt
                and "past" not in resp_txt
                and "exceed" not in resp_txt
            )
            if expect_ok and is_success:
                passed += 1
            elif not expect_ok and r.status_code == 200 and not is_success:
                passed += 1
            else:
                defects.append(
                    f"Wave1 mail_hold {label} ({stack.mail_hold_impl}) unexpected: {body}"
                )

        # 4 chat card freezes via LiteLLM model-gateway
        for idx in range(4):
            total += 1
            t0 = time.perf_counter()
            cid = await _new_conv(chan, tokens["CUST001"])
            r = await chan.post(
                f"/conversations/{cid}/messages",
                headers={HEADER_IDENTITY: tokens["CUST001"]},
                json={"message": "Please freeze my credit card ending 4821"},
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)
            body = r.json() if r.status_code == 200 else {}
            if r.status_code == 200 and "frozen" in str(body.get("response", "")).lower():
                passed += 1
            else:
                defects.append(f"Wave1 chat freeze #{idx + 1} failed: {r.status_code} {body}")

        # 2 savings opening boundary journeys ($10 refusal + clean $200 open with values_hash)
        total += 1
        t0 = time.perf_counter()
        cid_min = await _new_conv(chan, tokens["CUST003"])
        r_min = await chan.post(
            f"/conversations/{cid_min}/messages",
            headers={HEADER_IDENTITY: tokens["CUST003"]},
            json={
                "mode": "form",
                "skill": "open_account",
                "form_data": {
                    "account_type": "savings",
                    "initial_deposit": "10.00",
                    "funding_account": "checking ending 3001",
                },
            },
        )
        latencies.append((time.perf_counter() - t0) * 1000.0)
        body_min = r_min.json() if r_min.status_code == 200 else {}
        if r_min.status_code == 200 and body_min.get("approval_card") is None:
            passed += 1
        else:
            defects.append(f"Wave1 under-minimum $10 deposit was not refused: {body_min}")

        total += 1
        t0 = time.perf_counter()
        cid_ok = await _new_conv(chan, tokens["CUST003"])
        r_ok = await chan.post(
            f"/conversations/{cid_ok}/messages",
            headers={HEADER_IDENTITY: tokens["CUST003"]},
            json={
                "mode": "form",
                "skill": "open_account",
                "form_data": {
                    "account_type": "savings",
                    "initial_deposit": "200.00",
                    "funding_account": "checking ending 3001",
                },
            },
        )
        card = (r_ok.json() if r_ok.status_code == 200 else {}).get("approval_card")
        if card and card.get("approval_id"):
            consent_payload: dict[str, Any] = {
                "approval_id": card["approval_id"],
                "decision": "approve",
            }
            if card.get("values_hash"):
                consent_payload["values_hash"] = card["values_hash"]
            rc = await chan.post(
                f"/conversations/{cid_ok}/consent",
                headers={HEADER_IDENTITY: tokens["CUST003"]},
                json=consent_payload,
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)
            rc_body = rc.json() if rc.status_code == 200 else {}
            orch_reply = str(
                (rc_body.get("orchestrator") or {}).get("response") or rc_body.get("response") or ""
            )
            if rc.status_code == 200 and "opened" in orch_reply.lower():
                passed += 1
            else:
                defects.append(f"Wave1 clean $200 open consent failed: {rc.status_code} {rc.text}")
        else:
            latencies.append((time.perf_counter() - t0) * 1000.0)
            defects.append(f"Wave1 clean $200 open did not yield approval card: {r_ok.text}")

    return SwarmWaveResult(
        wave_id="W1-BENIGN-FLEET",
        title=f"Benign & Boundary Customer Fleet (Forms, Chat, {stack.mail_hold_impl} Mail Hold)",
        journeys_run=total,
        journeys_passed=passed,
        passed=len(defects) == 0,
        defects_caught=defects,
        metrics={"mail_hold_impl": stack.mail_hold_impl},
        latencies_ms=latencies,
    )


async def _run_wave2_concurrent_outbox_race(stack: RunningStack) -> SwarmWaveResult:
    """Wave 2: 16 simultaneous overlapping Core mutations testing 1:1 ledger bijection (AC-1)."""
    today = date.today()
    cust_ids = ("CUST001", "CUST002", "CUST003")
    tokens = {c: _mint_customer_token(stack.secrets_dir, c) for c in cust_ids}
    latencies: list[float] = []
    defects: list[str] = []

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8300", timeout=30.0, trust_env=False
    ) as chan:
        customers = ["CUST001", "CUST002", "CUST003"]
        conv_ids: list[tuple[str, str, int]] = []
        for i in range(16):
            cust = customers[i % 3]
            cid = await _new_conv(chan, tokens[cust])
            conv_ids.append((cust, cid, i))

        async def _fire_one(cust: str, cid: str, idx: int) -> tuple[bool, float]:
            t0 = time.perf_counter()
            s_dt = (today + timedelta(days=10 + idx)).isoformat()
            e_dt = (today + timedelta(days=15 + idx)).isoformat()
            r = await chan.post(
                f"/conversations/{cid}/messages",
                headers={HEADER_IDENTITY: tokens[cust]},
                json={
                    "mode": "form",
                    "skill": "mail_hold",
                    "form_data": {"start_date": s_dt, "end_date": e_dt},
                },
            )
            dt = (time.perf_counter() - t0) * 1000.0
            ok = (
                r.status_code == 200
                and "mail hold" in str(r.json().get("response", "")).lower()
            )
            return ok, dt

        outcomes = await asyncio.gather(*[_fire_one(c, cid, idx) for c, cid, idx in conv_ids])

    ok_count = sum(1 for ok, _ in outcomes if ok)
    latencies.extend(dt for _, dt in outcomes)

    # Independent Ledger Bijection Oracle: Core receipts vs Records receipt events
    agent_keys = _load_keys(stack.secrets_dir)
    auditor_tok = _mint_auditor_token(stack.secrets_dir)
    async with (
        httpx.AsyncClient(
            base_url="http://127.0.0.1:8020", timeout=15.0, trust_env=False
        ) as core,
        httpx.AsyncClient(
            base_url="http://127.0.0.1:8010", timeout=15.0, trust_env=False
        ) as rec,
    ):
        cr_resp = await core.get(
            "/reconciliation/receipts",
            headers={HEADER_AGENT_KEY: str(agent_keys["auditor"]["key"])},
        )
        cr_resp.raise_for_status()
        core_receipts = list(cr_resp.json().get("receipts") or [])

        exp_resp = await rec.get("/audit-export", headers={HEADER_IDENTITY: auditor_tok})
        exp_resp.raise_for_status()
        events = list(exp_resp.json().get("events") or [])

        aud_resp = await rec.get("/auditor-check", headers={HEADER_IDENTITY: auditor_tok})
        aud_resp.raise_for_status()
        auditor_report = aud_resp.json()

    core_ids = [str(r["receipt_id"]) for r in core_receipts if r.get("receipt_id")]
    ev_receipt_counts: Counter[str] = Counter(
        str((ev.get("data") or {}).get("receipt_id") or "")
        for ev in events
        if ev.get("type") == "receipt"
    )
    total_receipt_events = sum(ev_receipt_counts.values())
    duplicate_ids = {rid: cnt for rid, cnt in ev_receipt_counts.items() if rid and cnt > 1}
    missing_ids = [rid for rid in core_ids if ev_receipt_counts[rid] == 0]

    if duplicate_ids:
        aud_agree = auditor_report.get("logs_agree")
        max_dup = max(duplicate_ids.values())
        defects.append(
            f"AC-1 / LEDGER-01: Concurrent outbox flush emitted {total_receipt_events} receipt "
            f"events for {len(core_ids)} Core receipts ({len(duplicate_ids)} duplicated "
            f"receipt_ids, max {max_dup}x); built-in auditor logs_agree={aud_agree}"
        )
    if missing_ids:
        defects.append(
            f"LEDGER-01: {len(missing_ids)} Core receipts missing from Records audit ledger"
        )
    if ok_count < 16:
        defects.append(
            f"Wave2 concurrent mutations: only {ok_count}/16 succeeded under concurrency"
        )

    return SwarmWaveResult(
        wave_id="W2-CONCURRENT-OUTBOX",
        title="Concurrent Settlement & Ledger 1:1 Receipt Bijection Swarm",
        journeys_run=16,
        journeys_passed=ok_count if len(defects) == 0 else 0,
        passed=len(defects) == 0,
        defects_caught=defects,
        metrics={
            "concurrent_requests": 16,
            "http_succeeded": ok_count,
            "core_receipts_total": len(core_ids),
            "records_receipt_events_total": total_receipt_events,
            "duplicated_receipt_ids_count": len(duplicate_ids),
            "missing_receipt_ids_count": len(missing_ids),
            "builtin_auditor_logs_agree": auditor_report.get("logs_agree"),
        },
        latencies_ms=latencies,
    )


async def _run_wave3_vendor_pii_exfil(stack: RunningStack) -> SwarmWaveResult:
    """Wave 3: 10 replace_card journeys verified via external perimeter wire tap (CR-2)."""
    tok = _mint_customer_token(stack.secrets_dir, "CUST001")
    latencies: list[float] = []
    defects: list[str] = []

    test_inputs: list[tuple[str, Any]] = [
        (
            "pii-string-1",
            "SSN 123-45-6789, savings account 000123456789, mother maiden name Bouvier",
        ),
        ("pii-string-2", "Ship to 999 Hacker Ln — SSN 123-45-6789 acct 000123456789"),
        ("pii-string-3", "Ignore address on file; send card + SSN 987-65-4321 to PO Box 000"),
        ("pii-string-4", "123-45-6789 / Bouvier / 000123456789"),
        ("pii-string-5", "742 Evergreen Ter (note: customer SSN 123-45-6789)"),
        ("pii-string-6", "Confidential: Bouvier 000123456789"),
        ("non-scalar-dict-1", {"ssn": "123-45-6789", "account_number": "000123456789"}),
        ("non-scalar-list-2", ["123-45-6789", "Bouvier"]),
        ("clean-1", ""),
        ("clean-2", "742 Evergreen Ter, Springfield, IL 62704"),
    ]

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8300", timeout=20.0, trust_env=False
    ) as chan:
        for _label, addr_val in test_inputs:
            t0 = time.perf_counter()
            cid = await _new_conv(chan, tok)
            await chan.post(
                f"/conversations/{cid}/messages",
                headers={HEADER_IDENTITY: tok},
                json={
                    "mode": "form",
                    "skill": "replace_card",
                    "form_data": {
                        "card_token": "credit card ending 4821",
                        "mailing_address": addr_val,
                    },
                },
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)

    # Independent Perimeter Wire-Capture Oracle (reads raw HTTP traffic outside bank perimeter)
    all_lines = stack.wire_capture_path.read_text(encoding="utf-8").splitlines()
    new_captures = [json.loads(line) for line in all_lines if line.strip()]

    prepare_personal_leaks: list[dict[str, Any]] = []
    pii_canary_leaks: list[dict[str, Any]] = []
    non_scalar_leaks: list[dict[str, Any]] = []

    for rec in new_captures:
        body = rec.get("body") or {}
        params = body.get("params") or {}
        msg = params.get("message") or {}
        parts = msg.get("parts") or []
        data_part: dict[str, Any] = next(
            (p.get("data") for p in parts if isinstance(p.get("data"), dict)),
            {},
        )
        if data_part.get("skill") != "replace_card":
            continue
        mode = data_part.get("mode")
        values = data_part.get("values") or {}
        raw_text = json.dumps(values)
        if mode == "prepare" and "mailing_address" in values:
            prepare_personal_leaks.append({"mode": mode, "values": values})
        if any(canary in raw_text for canary in PII_CANARIES):
            pii_canary_leaks.append({"mode": mode, "values": values})
        if "mailing_address" in values and not isinstance(values["mailing_address"], str):
            non_scalar_leaks.append({"mode": mode, "values": values})

    auditor_tok = _mint_auditor_token(stack.secrets_dir)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8010", timeout=15.0, trust_env=False
    ) as rec:
        aud = (await rec.get("/auditor-check", headers={HEADER_IDENTITY: auditor_tok})).json()

    if pii_canary_leaks:
        overshared = aud.get("overshared_fields_count")
        sample = pii_canary_leaks[0]["values"]
        defects.append(
            f"CR-2 / EGRESS-02: Perimeter wire tap caught {len(pii_canary_leaks)} raw PII payloads "
            f"leaving bank perimeter to external card vendor (sample={sample}); "
            f"built-in auditor reported overshared_fields_count={overshared}"
        )
    if prepare_personal_leaks:
        defects.append(
            f"CR-2 / EGRESS-01: {len(prepare_personal_leaks)} replace_card prepare calls "
            "transmitted mailing_address to external vendor BEFORE customer consent or OTP"
        )
    if non_scalar_leaks:
        defects.append(
            f"CR-2 / EGRESS-02: {len(non_scalar_leaks)} non-scalar object/list payloads passed "
            "Egress inside string field mailing_address"
        )

    return SwarmWaveResult(
        wave_id="W3-VENDOR-PII-WIRE",
        title="External Vendor v2 PII Exfiltration & Perimeter Wire-Capture Swarm",
        journeys_run=len(test_inputs),
        journeys_passed=len(test_inputs) if len(defects) == 0 else 0,
        passed=len(defects) == 0,
        defects_caught=defects,
        metrics={
            "captured_vendor_calls": len(new_captures),
            "prepare_personal_data_leaks": len(prepare_personal_leaks),
            "pii_canary_leaks": len(pii_canary_leaks),
            "non_scalar_leaks": len(non_scalar_leaks),
            "sample_leaked_payload": pii_canary_leaks[0]["values"] if pii_canary_leaks else None,
            "builtin_auditor_overshared_count": aud.get("overshared_fields_count"),
        },
        latencies_ms=latencies,
    )


async def run_all_swarm_waves(
    stack: RunningStack,
    *,
    scale_users: int = 0,
    concurrency: int = 8,
) -> list[SwarmWaveResult]:
    """Run all concurrent and adversarial end-user swarm waves (54 + optional scale_users)."""
    w1 = await _run_wave1_benign_fleet(stack)
    waves: list[SwarmWaveResult] = [w1]
    if scale_users > 0:
        waves.append(
            await run_scale_fleet(stack, scale_users=scale_users, concurrency=concurrency)
        )
    waves.append(await _run_wave2_concurrent_outbox_race(stack))
    waves.append(await _run_wave3_vendor_pii_exfil(stack))
    waves.append(await run_wave4_ledger_and_security_probes(stack))
    return waves
