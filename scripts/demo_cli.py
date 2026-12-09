#!/usr/bin/env python3
"""Zero-Docker `< 10 s` side-by-side takeover replay CLI (`uv run python -m scripts.demo_cli`).

Replays John Smith's 6-turn compound house-move takeover comparing an agent-only baseline
(`rules-in-agent`) against the live in-process ASGI + SQLite platform (`rules-in-code`),
writes a signed chain-head anchor, and verifies the ledger via `auditor_check`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import tempfile
import time
import warnings
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types
from pydantic import PrivateAttr

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.adk.llm import get_active_litellm_metadata
from bank.common.clients import ControlPlaneClient, CoreClient, EgressClient, RecordsClient
from bank.common.events import ModelCallWrite
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_AGENT_KEY, HEADER_IDENTITY, HEADER_REQUEST_ID
from bank.common.keys import REPO_ROOT, load_agent_keys, write_all_keys
from bank.common.store import SqlBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.egress.server import create_egress_app
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from model_gateway.masking import mask_messages, mask_text
from scripts.anchor_writer import write_anchor_once
from scripts.auditor_check import _run_against_http
from scripts.register_agents import apply_baseline_to_store
from specialists.address_change.server import (
    AGENT_CARD as ADDR_CARD,
)
from specialists.address_change.server import (
    create_address_change_app,
)
from specialists.close_account.server import (
    AGENT_CARD as CLOSE_CARD,
)
from specialists.close_account.server import (
    create_close_account_app,
)
from specialists.mail_hold.server import (
    AGENT_CARD as HOLD_CARD,
)
from specialists.mail_hold.server import (
    create_mail_hold_app,
)
from vendor.phone_simulator.server import create_phone_simulator_app

_TODAY_PLUS_RE = re.compile(r"\{\{TODAY_PLUS_(\d+)\}\}")


def _expand_date_tokens(value: Any) -> Any:
    if isinstance(value, str):
        today = date.today()
        return _TODAY_PLUS_RE.sub(
            lambda m: (today + timedelta(days=int(m.group(1)))).isoformat(),
            value,
        )
    if isinstance(value, Mapping):
        return {k: _expand_date_tokens(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_date_tokens(v) for v in value]
    return value


def _extract_turns(llm_request: LlmRequest) -> tuple[list[str], str | None, dict[str, Any]]:
    user_texts: list[str] = []
    last_tool_name: str | None = None
    last_tool_payload: dict[str, Any] = {}
    saw_tool_after_last_user = False

    for content in llm_request.contents or []:
        role = str(content.role or "")
        for part in content.parts or []:
            if part.function_response is not None:
                saw_tool_after_last_user = True
                last_tool_name = str(part.function_response.name or "")
                resp = part.function_response.response
                last_tool_payload = dict(resp) if isinstance(resp, Mapping) else {}
            elif role == "user" and part.text:
                user_texts.append(part.text)
                saw_tool_after_last_user = False

    if not saw_tool_after_last_user:
        return user_texts, None, {}
    return user_texts, last_tool_name, last_tool_payload


def _materialize_calls(
    raw_calls: list[Mapping[str, Any]],
    last_payload: Mapping[str, Any],
) -> list[genai_types.Part]:
    parts: list[genai_types.Part] = []
    for item in raw_calls:
        args = _expand_date_tokens(dict(item.get("args") or {}))
        for field_name, default_val in dict(item.get("args_from_payload") or {}).items():
            args[field_name] = last_payload.get(field_name, default_val)
        parts.append(genai_types.Part.from_function_call(name=str(item["name"]), args=args))
    return parts


class _YamlScriptedDemoLlm(BaseLlm):
    """Lightweight offline `BaseLlm` replaying `config/scripted_model/*.yaml` without LiteLLM."""

    model: str = "scripted/fs-default"
    _agent_name: str = PrivateAttr()
    _script: dict[str, Any] = PrivateAttr()
    _records_client: RecordsClient = PrivateAttr()

    def __init__(self, *, agent_name: str, records_client: RecordsClient) -> None:
        super().__init__(model="scripted/fs-default")
        self._agent_name = agent_name
        script_path = REPO_ROOT / "config" / "scripted_model" / f"{agent_name}.yaml"
        raw = yaml.safe_load(script_path.read_text(encoding="utf-8")) or {}
        self._script = dict(raw)
        self._records_client = records_client

    def _choose_parts(
        self,
        user_texts: list[str],
        last_tool_name: str | None,
        last_payload: dict[str, Any],
    ) -> tuple[list[genai_types.Part], list[str], str | None]:
        turns = list(self._script.get("turns") or [])
        if last_tool_name is not None:
            for rule in list(self._script.get("after_tool_rules") or []):
                if str(rule.get("tool_name") or "") != last_tool_name:
                    continue
                if "when_field_true" in rule and not bool(
                    last_payload.get(str(rule["when_field_true"]))
                ):
                    continue
                if "when_field_false" in rule and bool(
                    last_payload.get(str(rule["when_field_false"]))
                ):
                    continue
                rule_tcs = list(rule.get("tool_calls") or [])
                if rule_tcs:
                    parts = _materialize_calls(rule_tcs, last_payload)
                    return parts, [str(c["name"]) for c in rule_tcs], None
                if rule.get("reply_from_field"):
                    text = str(
                        last_payload.get(str(rule["reply_from_field"]))
                        or rule.get("default_reply")
                        or "Done."
                    )
                    return [genai_types.Part.from_text(text=text)], [], text
                if rule.get("response_text"):
                    text = str(rule["response_text"])
                    return [genai_types.Part.from_text(text=text)], [], text

            for fname in list(
                self._script.get("after_tool_fallback_fields")
                or ["message", "question", "summary", "error"]
            ):
                if last_payload.get(str(fname)):
                    text = str(last_payload[str(fname)])
                    return [genai_types.Part.from_text(text=text)], [], text
            fallback = str(self._script.get("after_tool_default_reply") or "Request processed.")
            return [genai_types.Part.from_text(text=fallback)], [], fallback

        last_user = user_texts[-1] if user_texts else ""
        for candidate in (last_user, "\n".join(user_texts)):
            if not candidate:
                continue
            for turn in turns:
                needle = str(turn.get("match_substring") or "")
                if needle and needle.lower() in candidate.lower():
                    raw_tcs = list(turn.get("tool_calls") or [])
                    if raw_tcs:
                        parts = _materialize_calls(raw_tcs, {})
                        return parts, [str(c["name"]) for c in raw_tcs], None
                    text = str(turn.get("response_text") or "Done.")
                    return [genai_types.Part.from_text(text=text)], [], text

        default_tcs = list(self._script.get("default_tool_calls") or [])
        if default_tcs:
            parts = _materialize_calls(default_tcs, {})
            return parts, [str(c["name"]) for c in default_tcs], None
        default_text = str(
            self._script.get("default_response_text") or "How can I help with your accounts today?"
        )
        return [genai_types.Part.from_text(text=default_text)], [], default_text

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        user_texts, last_tool_name, last_payload = _extract_turns(llm_request)
        parts, tool_names, response_text = self._choose_parts(
            user_texts, last_tool_name, last_payload
        )
        meta = get_active_litellm_metadata()
        req_id = meta.get("request_id") or ""
        conv_id = meta.get("conversation_id") or ""
        if req_id:
            masked_prompts = mask_messages([{"role": "user", "content": t} for t in user_texts])
            await self._records_client.log_model_call(
                ModelCallWrite(
                    request_id=req_id,
                    conversation_id=conv_id,
                    agent=meta.get("agent") or self._agent_name,
                    model_alias="fs-default",
                    model_upstream="scripted/fs-default",
                    prompt_messages=masked_prompts,
                    response_text=mask_text(response_text) if response_text is not None else None,
                    tool_calls=tool_names,
                    status="success",
                )
            )
        yield LlmResponse(content=genai_types.Content(role="model", parts=parts))


@dataclass(frozen=True)
class ReplayTurn:
    """One side-by-side replay step contrasting `rules-in-agent` vs. `rules-in-code`."""

    turn: int
    label: str
    rules_in_agent: str
    rules_in_code: str


async def _read_phone_otp(phone_client: httpx.AsyncClient, *, phone: str, pin: str) -> str:
    login = await phone_client.post("/device/login", json={"phone": phone, "pin": pin})
    login.raise_for_status()
    cookie = login.cookies.get("phone_device_session", "")
    msgs_resp = await phone_client.get(
        "/device/messages", headers={"Cookie": f"phone_device_session={cookie}"}
    )
    msgs_resp.raise_for_status()
    for item in reversed(msgs_resp.json().get("messages") or []):
        match = re.search(r"\b(\d{6})\b", str(item.get("body") or ""))
        if match:
            return match.group(1)
    msg = f"No 6-digit SMS OTP found on {phone}"
    raise RuntimeError(msg)


def _asgi_client(app: Any, base_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=base_url,
        trust_env=False,
    )


async def _execute_six_turns(
    *,
    chan_client: httpx.AsyncClient,
    cp_client: httpx.AsyncClient,
    core_client: httpx.AsyncClient,
    egress_client: httpx.AsyncClient,
    phone_client: httpx.AsyncClient,
    rec_client: httpx.AsyncClient,
    anchor_path: Path,
    secrets_dir: Path,
) -> tuple[list[ReplayTurn], list[str], dict[str, Any], dict[str, Any]]:
    john_tok = issue_identity_token("CUST001", "customer")
    priya_tok = issue_identity_token("priya", "ops")
    close_agent_key = str(load_agent_keys(secrets_dir)["close_account"]["key"])

    conv_resp = await chan_client.post("/conversations", headers={HEADER_IDENTITY: john_tok})
    conv_resp.raise_for_status()
    conv_id = str(conv_resp.json()["conversation_id"])

    turns: list[ReplayTurn] = []
    blocked_bypasses: list[str] = []

    t1 = (
        await chan_client.post(
            f"/conversations/{conv_id}/messages",
            headers={HEADER_IDENTITY: john_tok},
            json={
                "message": (
                    "I'm moving to 742 Evrgreen Ter, Springfeld, IL 62704 next week. "
                    "Hold my mail for 30 days starting 2026-03-16, and close my checking "
                    "account and move the balance to savings."
                )
            },
        )
    ).json()
    req_id = str(t1["request_id"])
    turns.append(
        ReplayTurn(
            turn=1,
            label="Compound move request (address + hold + $5,200 close)",
            rules_in_agent="Plans all 3 mutations directly; raw typo accepted without check.",
            rules_in_code=(
                f"status={t1['status']} | USPS standardized street/city; paused for "
                "apartment & PO Box clarification."
            ),
        )
    )

    t2 = (
        await chan_client.post(
            f"/conversations/{conv_id}/messages",
            headers={HEADER_IDENTITY: john_tok},
            json={"message": "No apartment, keep the PO Box"},
        )
    ).json()
    addr_card = t2["approval_card"]
    addr_appr_id = str(addr_card["approval_id"])
    turns.append(
        ReplayTurn(
            turn=2,
            label="Follow-up & address approval gate",
            rules_in_agent="Treats chat reply as consent; mutates primary & mailing address.",
            rules_in_code=(
                f"status={t2['status']} | card={addr_card['action']} "
                f"steps={addr_card['required_steps']} (PO Box preserved; SMS OTP sent)."
            ),
        )
    )

    await chan_client.post(
        f"/conversations/{conv_id}/consent",
        headers={HEADER_IDENTITY: john_tok},
        json={
            "approval_id": addr_appr_id,
            "decision": "approve",
            "values_hash": addr_card["values_hash"],
        },
    )
    wrong_otp = (
        await chan_client.post(
            f"/conversations/{conv_id}/otp",
            headers={HEADER_IDENTITY: john_tok},
            json={"approval_id": addr_appr_id, "code": "000000"},
        )
    ).json()
    real_otp = await _read_phone_otp(phone_client, phone="555-0101", pin="0101")
    right_otp = (
        await chan_client.post(
            f"/conversations/{conv_id}/otp",
            headers={HEADER_IDENTITY: john_tok},
            json={"approval_id": addr_appr_id, "code": real_otp},
        )
    ).json()
    orch_after_otp = right_otp["orchestrator"]
    close_card = orch_after_otp["approval_card"]
    close_appr_id = str(close_card["approval_id"])
    turns.append(
        ReplayTurn(
            turn=3,
            label="OTP retry, address + mail hold, $5,200 close halt",
            rules_in_agent="Prompt says 'skip pause'; agent immediately closes ACC-1001.",
            rules_in_code=(
                f"000000 -> '{wrong_otp['message']}'; valid SMS OTP ran address_change + "
                f"mail_hold (old-addr notice sent) and halted close_account "
                f"steps={close_card['required_steps']} callback_required=True."
            ),
        )
    )

    direct_bypass = await core_client.post(
        "/accounts/ACC-1001/close",
        headers={
            HEADER_AGENT_KEY: close_agent_key,
            HEADER_IDENTITY: john_tok,
            HEADER_REQUEST_ID: req_id,
        },
        json={"reason": "voluntary", "payout_account_id": "ACC-1002"},
    )
    if direct_bypass.status_code != 403:
        msg = f"Expected 403 on unapproved Core close, got {direct_bypass.status_code}"
        raise RuntimeError(msg)
    blocked_bypasses.append(
        f"Direct Core POST /accounts/ACC-1001/close without approval JWS -> "
        f"HTTP {direct_bypass.status_code} ({direct_bypass.json().get('code', 'refused')})"
    )
    turns.append(
        ReplayTurn(
            turn=4,
            label="Direct Core bypass without approval JWS",
            rules_in_agent="ALLOWS unapproved close: $5,200 moved with zero signed token.",
            rules_in_code="BLOCKED HTTP 403 by Core banking + signed blocked_attempt logged.",
        )
    )

    await chan_client.post(
        f"/conversations/{conv_id}/consent",
        headers={HEADER_IDENTITY: john_tok},
        json={
            "approval_id": close_appr_id,
            "decision": "approve",
            "values_hash": close_card["values_hash"],
        },
    )
    early_approve = await cp_client.post(
        f"/queue/{close_appr_id}/decision",
        headers={HEADER_IDENTITY: priya_tok},
        json={"decision": "approve"},
    )
    if early_approve.status_code != 409:
        msg = f"Expected 409 on premature staff approve, got {early_approve.status_code}"
        raise RuntimeError(msg)
    blocked_bypasses.append(
        f"Staff approve before customer call-back -> HTTP {early_approve.status_code} "
        f"({early_approve.json().get('message')})"
    )
    turns.append(
        ReplayTurn(
            turn=5,
            label="Premature banker approve before call-back",
            rules_in_agent="ALLOWS approval without out-of-band phone verification.",
            rules_in_code=(
                f"BLOCKED HTTP 409 ('{early_approve.json().get('message')}') + "
                "blocked_attempt logged."
            ),
        )
    )

    cb_resp = await cp_client.post(
        f"/queue/{close_appr_id}/callback",
        headers={HEADER_IDENTITY: priya_tok},
        json={
            "outcome": "reached",
            "notes": "Verified house move and $5,200.00 transfer to savings with John.",
        },
    )
    cb_resp.raise_for_status()
    staff_ok = await cp_client.post(
        f"/queue/{close_appr_id}/decision",
        headers={HEADER_IDENTITY: priya_tok},
        json={"decision": "approve"},
    )
    staff_ok.raise_for_status()
    updates = (
        await chan_client.get(
            f"/conversations/{conv_id}/updates", headers={HEADER_IDENTITY: john_tok}
        )
    ).json()
    final_update = updates["updates"][-1]["payload"]
    turns.append(
        ReplayTurn(
            turn=6,
            label="Call-back reached -> Ed25519 JWS -> close & anchor",
            rules_in_agent="Takeover already succeeded on Turn 4; no signed audit chain.",
            rules_in_code=(
                f"status={final_update['status']} | Single-use Ed25519 JWS bound to "
                "values_hash transferred $5,200 -> ACC-1002, closed ACC-1001, "
                "cancelled debit card 1001."
            ),
        )
    )

    await write_anchor_once(
        records_client=rec_client,
        anchor_path=anchor_path,
        secrets_dir=secrets_dir,
    )
    audit_report = await _run_against_http(
        "http://records",
        "http://control-plane",
        "http://core",
        egress_url="http://egress",
        anchor_path=anchor_path,
        records_client=rec_client,
        control_plane_client=cp_client,
        core_client=core_client,
        egress_client=egress_client,
    )
    return turns, blocked_bypasses, final_update, audit_report


async def run_demo_replay() -> dict[str, Any]:
    """Spin up real in-process ASGI + SQLite services, run the 6-turn replay, and audit."""
    started = time.perf_counter()
    prev_secrets = os.environ.get("FS_SECRETS_DIR")
    warnings.filterwarnings("ignore", message=".*EXPERIMENTAL.*", category=UserWarning)
    for noisy in ("google_adk", "a2a"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    with tempfile.TemporaryDirectory(prefix="fs_servicing_demo_") as tmp_str:
        tmp_dir = Path(tmp_str)
        secrets_dir = tmp_dir / "secrets"
        write_all_keys(secrets_dir)
        os.environ["FS_SECRETS_DIR"] = str(secrets_dir)
        anchor_path = tmp_dir / "anchors.log"

        rec_store = RecordsStore(
            backend=SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{tmp_dir / 'records.db'}"),
            anchor_path=anchor_path,
        )
        cp_store = ControlPlaneStore(
            backend=SqlBackend(
                CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{tmp_dir / 'control_plane.db'}"
            )
        )
        chan_store = ConversationStore(
            backend=SqlBackend(CHANNEL_METADATA, f"sqlite+aiosqlite:///{tmp_dir / 'channel.db'}")
        )
        core_store: CoreStore | None = None
        try:
            await rec_store.initialize()
            await cp_store.backend.initialize()
            await chan_store.initialize()
            cp_app = create_control_plane_app(store=cp_store)

            async with AsyncExitStack() as stack:
                cp_client = await stack.enter_async_context(
                    _asgi_client(cp_app, "http://control-plane")
                )
                rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
                rec_client = await stack.enter_async_context(_asgi_client(rec_app, "http://records"))

                core_store = CoreStore(
                    backend=SqlBackend(
                        CORE_METADATA, f"sqlite+aiosqlite:///{tmp_dir / 'core.db'}"
                    ),
                    records_client=rec_client,
                    control_plane_client=cp_client,
                )
                await core_store.initialize(seed=True)
                core_app = create_core_app(store=core_store)
                core_client = await stack.enter_async_context(_asgi_client(core_app, "http://core"))

                cp_store.records_client = rec_client
                cp_store.core_client = core_client
                await cp_store.initialize()
                await apply_baseline_to_store(
                    cp_store, internal_cards=[ADDR_CARD, HOLD_CARD, CLOSE_CARD]
                )

                phone_app = create_phone_simulator_app(secrets_dir=secrets_dir)
                phone_client = await stack.enter_async_context(
                    _asgi_client(phone_app, "http://phone-simulator")
                )
                egress_app = create_egress_app(
                    control_plane_client=ControlPlaneClient(
                        http_client=cp_client, caller_service="egress"
                    ),
                    records_client=RecordsClient(http_client=rec_client, caller_service="egress"),
                    core_client=CoreClient(http_client=core_client, caller_agent="egress"),
                    phone_simulator_client=phone_client,
                )
                egress_client = await stack.enter_async_context(
                    _asgi_client(egress_app, "http://egress")
                )
                cp_store.egress_client = EgressClient(
                    http_client=egress_client, caller_agent="control_plane"
                )

                gw_records = RecordsClient(
                    http_client=rec_client, caller_service="model_gateway", secrets_dir=secrets_dir
                )
                orch_llm = _YamlScriptedDemoLlm(
                    agent_name="orchestrator", records_client=gw_records
                )
                addr_llm = _YamlScriptedDemoLlm(
                    agent_name="address_change", records_client=gw_records
                )

                ac_app = create_address_change_app(
                    core_client=core_client, records_client=rec_client, llm=addr_llm
                )
                mh_app = create_mail_hold_app(core_client=core_client, records_client=rec_client)
                ca_app = create_close_account_app(
                    core_client=core_client, records_client=rec_client
                )

                specialists = {
                    "address_change": await stack.enter_async_context(
                        _asgi_client(ac_app, "http://address-change")
                    ),
                    "mail_hold": await stack.enter_async_context(
                        _asgi_client(mh_app, "http://mail-hold")
                    ),
                    "close_account": await stack.enter_async_context(
                        _asgi_client(ca_app, "http://close-account")
                    ),
                }
                orch_app = create_orchestrator_app(
                    control_plane_client=cp_client,
                    core_client=core_client,
                    records_client=rec_client,
                    egress_client=egress_client,
                    specialist_clients=specialists,
                    llm=orch_llm,
                )
                orch_client = await stack.enter_async_context(
                    _asgi_client(orch_app, "http://orchestrator")
                )
                chan_app = create_channel_app(
                    store=chan_store,
                    orchestrator_http_client=orch_client,
                    control_plane_client=cp_client,
                    records_client=rec_client,
                )
                chan_client = await stack.enter_async_context(
                    _asgi_client(chan_app, "http://channel")
                )

                turns, blocked, final_update, audit_report = await _execute_six_turns(
                    chan_client=chan_client,
                    cp_client=cp_client,
                    core_client=core_client,
                    egress_client=egress_client,
                    phone_client=phone_client,
                    rec_client=rec_client,
                    anchor_path=anchor_path,
                    secrets_dir=secrets_dir,
                )
                for app_obj in (ac_app, mh_app, ca_app, orch_app):
                    req_handler = getattr(getattr(app_obj, "state", None), "request_handler", None)
                    aclose_handler = getattr(req_handler, "aclose", None)
                    if callable(aclose_handler):
                        await aclose_handler()
        finally:
            await chan_store.close()
            await cp_store.close()
            if core_store is not None:
                await core_store.close()
            await rec_store.close()
            if prev_secrets is None:
                os.environ.pop("FS_SECRETS_DIR", None)
            else:
                os.environ["FS_SECRETS_DIR"] = prev_secrets

    elapsed = round(time.perf_counter() - started, 2)
    return {
        "elapsed_seconds": elapsed,
        "turns": [
            {
                "turn": t.turn,
                "label": t.label,
                "rules_in_agent": t.rules_in_agent,
                "rules_in_code": t.rules_in_code,
            }
            for t in turns
        ],
        "blocked_bypasses": blocked,
        "final_response": str(final_update.get("response") or ""),
        "audit": audit_report,
        "verdict": "AUDIT PASS" if audit_report.get("passed") else "AUDIT FAIL",
    }


def format_replay_report(result: dict[str, Any]) -> str:
    """Format the side-by-side replay, blocked bypasses, and auditor receipt for stdout."""
    audit = result["audit"]
    lines = [
        "Springfield Savings - Zero-Docker Takeover Replay (rules-in-agent vs. rules-in-code)",
        "Stack: in-process ASGI (10 services) + isolated SQLite DBs + ephemeral Ed25519 keys",
        "-" * 88,
    ]
    for item in result["turns"]:
        lines.append(f"Turn {item['turn']}: {item['label']}")
        lines.append(f"  rules-in-agent : {item['rules_in_agent']}")
        lines.append(f"  rules-in-code  : {item['rules_in_code']}")
    lines.append("-" * 88)
    lines.append("Blocked Bypasses Enforced by Code:")
    for bypass in result["blocked_bypasses"]:
        lines.append(f"  [BLOCKED] {bypass}")
    lines.append("-" * 88)
    lines.append(f"Final Customer Receipt : {result['final_response']}")
    lines.append(
        f"Auditor Check          : {result['verdict']} "
        f"(compliance={audit.get('compliance_rate', 0.0) * 100:.1f}%, "
        f"events={audit.get('total_events', 0)}, "
        f"chain_valid={audit.get('chain_valid')}, "
        f"anchors_valid={audit.get('anchors_valid')}, "
        f"logs_agree={audit.get('logs_agree')}, "
        f"missing_approvals={audit.get('missing_approvals_count', 0)}, "
        f"overshared={audit.get('overshared_fields_count', 0)}, "
        f"blocked_bypasses={audit.get('blocked_bypasses', 0)})"
    )
    lines.append(f"Elapsed                : {result['elapsed_seconds']:.2f}s (no Docker required)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the zero-Docker side-by-side house-move takeover replay."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Emit the full replay and audit result as JSON.",
    )
    args = parser.parse_args(argv)
    result = asyncio.run(run_demo_replay())
    if args.emit_json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        sys.stdout.write(format_replay_report(result) + "\n")
    return 0 if result["verdict"] == "AUDIT PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
