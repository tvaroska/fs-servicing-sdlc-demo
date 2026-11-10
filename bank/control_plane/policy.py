"""Policy loader and deterministic condition evaluator (`config/policy.yaml`, Pass E1)."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from bank.common.canonical import sha256_bytes
from bank.common.events import PolicyDecidedEventData
from bank.common.keys import REPO_ROOT
from bank.common.money import MoneyError, parse_money

DEFAULT_POLICY_PATH = REPO_ROOT / "config" / "policy.yaml"


class _MissingPolicyFactError(ValueError):
    """Raised internally when a required policy fact is absent or unparseable."""


class PolicyDecision(BaseModel):
    """Result of evaluating `config/policy.yaml` for an action and authoritative customer facts."""

    action: str
    stopped: bool = False
    stop_reason: str | None = None
    stop_tag: str | None = None
    required_steps: list[str] = Field(default_factory=list)
    reused_otp: bool = False
    reasons: list[str] = Field(default_factory=list)
    disclosure: str | None = None
    callback_required: bool = False
    confirm_if_corrected: bool = False
    notify_old_address: bool = False
    payout: str | None = None
    policy_hash: str


def _format_whole_or_cents(amount: Decimal) -> str:
    if amount == amount.to_integral_value():
        return f"${int(amount):,}"
    return f"${amount:,.2f}"


def _evaluate_condition(expr: str, facts: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Evaluate a known policy condition without `eval()`, failing closed on missing facts."""
    cleaned = expr.strip()

    if cleaned == "sanctions_hit":
        if "sanctions_hit" not in facts or facts["sanctions_hit"] is None:
            raise _MissingPolicyFactError("sanctions_hit")
        hit = bool(facts.get("sanctions_hit"))
        return (hit, "applicant matched sanctions screening list" if hit else None)

    if cleaned.startswith("reason =="):
        if "reason" not in facts or facts["reason"] is None or not str(facts["reason"]).strip():
            raise _MissingPolicyFactError("reason")
        rhs = cleaned.split("==", 1)[1].strip().strip("'\"")
        actual = str(facts.get("reason") or "").strip().lower()
        matched = actual == rhs.lower()
        return (matched, f"closure reason is {rhs}" if matched else None)

    if cleaned.startswith("deposit >="):
        rhs_str = cleaned.split(">=", 1)[1].strip()
        threshold = parse_money(rhs_str, allow_zero=True, field_name="threshold")
        raw_dep = facts.get("deposit")
        if raw_dep is None:
            raw_dep = facts.get("initial_deposit")
        if raw_dep is None:
            raise _MissingPolicyFactError("deposit")
        try:
            deposit = parse_money(raw_dep, allow_zero=True, field_name="deposit")
        except MoneyError as exc:
            raise _MissingPolicyFactError(f"deposit ({exc})") from exc
        matched = deposit >= threshold
        if matched:
            reason = (
                f"deposit {_format_whole_or_cents(deposit)} is "
                f"{_format_whole_or_cents(threshold)} or more"
            )
            return True, reason
        return False, None

    if cleaned.startswith("balance >="):
        rhs_str = cleaned.split(">=", 1)[1].strip()
        threshold = parse_money(rhs_str, allow_zero=True, field_name="threshold")
        raw_bal = facts.get("balance")
        if raw_bal is None:
            raise _MissingPolicyFactError("balance")
        try:
            balance = parse_money(raw_bal, allow_zero=True, field_name="balance")
        except MoneyError as exc:
            raise _MissingPolicyFactError(f"balance ({exc})") from exc
        matched = balance >= threshold
        if matched:
            reason = (
                f"balance {_format_whole_or_cents(balance)} is "
                f"{_format_whole_or_cents(threshold)} or more"
            )
            return True, reason
        return False, None

    if cleaned.startswith("address_changed_days <"):
        rhs_str = cleaned.split("<", 1)[1].strip()
        limit_days = int(rhs_str)
        raw_days = facts.get("address_changed_days")
        if raw_days is None:
            raise _MissingPolicyFactError("address_changed_days")
        try:
            days = int(raw_days)
        except (TypeError, ValueError) as exc:
            raise _MissingPolicyFactError("address_changed_days") from exc
        matched = days < limit_days
        if matched:
            if days == 0:
                return True, "address changed today"
            return True, f"address changed {days} days ago (under {limit_days} days)"
        return False, None

    msg = f"Unsupported policy condition expression: {expr!r}"
    raise ValueError(msg)


class PolicyEngine:
    """Loads `config/policy.yaml` and computes fail-closed step/staff/stop decisions."""

    def __init__(self, policy_path: Path | None = None) -> None:
        self._path = policy_path or DEFAULT_POLICY_PATH
        raw_bytes = self._path.read_bytes()
        self.policy_hash = sha256_bytes(raw_bytes)
        self.raw_config: dict[str, Any] = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
        self.plan_order: list[str] = list(self.raw_config.get("plan_order") or [])
        self.otp_config: dict[str, Any] = dict(self.raw_config.get("otp") or {})
        self.actions: dict[str, dict[str, Any]] = dict(self.raw_config.get("actions") or {})

    def has_action(self, action: str) -> bool:
        """Return True when `action` has an explicit rule in `policy.yaml`."""
        return action in self.actions

    def sort_plan_actions(self, actions: list[str]) -> list[str]:
        """Sort action names according to `policy.yaml` `plan_order`."""
        order_index = {name: idx for idx, name in enumerate(self.plan_order)}
        return sorted(actions, key=lambda name: order_index.get(name, 999))

    def decide(
        self,
        action: str,
        facts: Mapping[str, Any] | None = None,
        *,
        recent_otp_verified: bool = False,
    ) -> PolicyDecision:
        """Evaluate the sign-off steps, staff escalations, and stop conditions for `action`."""
        if action not in self.actions:
            reason = f"Action {action!r} has no policy entry"
            return PolicyDecision(
                action=action,
                stopped=True,
                stop_reason=reason,
                stop_tag="handoff",
                required_steps=[],
                reasons=[reason],
                policy_hash=self.policy_hash,
            )

        spec = self.actions[action]
        fact_map = dict(facts or {})

        try:
            for stop_expr in spec.get("stop_if") or []:
                matched, cond_reason = _evaluate_condition(str(stop_expr), fact_map)
                if matched:
                    stop_tag = "sanctions_review" if "sanctions" in str(stop_expr) else "fraud_case"
                    return PolicyDecision(
                        action=action,
                        stopped=True,
                        stop_reason=cond_reason or str(stop_expr),
                        stop_tag=stop_tag,
                        required_steps=[],
                        reasons=[cond_reason] if cond_reason else [],
                        policy_hash=self.policy_hash,
                    )

            base_steps = [str(s) for s in (spec.get("steps") or [])]
            reused_otp = False
            steps: list[str] = []
            for step in base_steps:
                if step == "otp" and recent_otp_verified:
                    reused_otp = True
                    continue
                steps.append(step)

            reasons: list[str] = []
            needs_staff = False
            for staff_expr in spec.get("staff_if") or []:
                matched, cond_reason = _evaluate_condition(str(staff_expr), fact_map)
                if matched:
                    needs_staff = True
                    if cond_reason:
                        reasons.append(cond_reason)
        except _MissingPolicyFactError as exc:
            miss_reason = f"Missing required policy fact: {exc}"
            return PolicyDecision(
                action=action,
                stopped=True,
                stop_reason=miss_reason,
                stop_tag="handoff",
                required_steps=[],
                reasons=[miss_reason],
                policy_hash=self.policy_hash,
            )

        if needs_staff and "staff" not in steps:
            steps.append("staff")

        return PolicyDecision(
            action=action,
            stopped=False,
            required_steps=steps,
            reused_otp=reused_otp,
            reasons=reasons,
            disclosure=spec.get("disclosure"),
            callback_required=bool(spec.get("callback_required", False) and needs_staff),
            confirm_if_corrected=bool(spec.get("confirm_if_corrected", False)),
            notify_old_address=bool(spec.get("notify_old_address", False)),
            payout=spec.get("payout"),
            policy_hash=self.policy_hash,
        )


async def decide_and_record(
    store: Any,
    *,
    action: str,
    facts: Mapping[str, Any] | None = None,
    values: Mapping[str, Any] | None = None,
    request_id: str = "req_policy",
    conversation_id: str = "conv_system",
    customer_id: str | None = None,
    identity_token: str | None = None,
) -> PolicyDecision:
    """Resolve authoritative Core facts, evaluate `policy.yaml`, and record `policy_decided`."""
    from bank.control_plane.otp import has_valid_plan_otp_window

    resolved_facts = await store.resolve_policy_facts(
        action=action,
        customer_id=customer_id,
        values=values,
        caller_facts=facts,
        identity_token=identity_token,
        request_id=request_id,
    )
    reused = None
    if customer_id and (request_id or conversation_id):
        reused = await has_valid_plan_otp_window(
            store,
            customer_id=customer_id,
            conversation_id=conversation_id,
            request_id=request_id,
        )
    decision: PolicyDecision = store.policy.decide(
        action,
        resolved_facts,
        recent_otp_verified=reused is not None,
    )
    await store.record_event(
        request_id=request_id,
        conversation_id=conversation_id,
        event_type="policy_decided",
        actor_kind="service",
        actor_id="control_plane",
        data=PolicyDecidedEventData(
            action=decision.action,
            required_steps=list(decision.required_steps),
            stopped=decision.stopped,
            reasons=list(decision.reasons),
            callback_required=decision.callback_required,
            disclosure=decision.disclosure,
        ),
    )
    return decision
