"""Pure `StepOutcome` and `ApprovalCardView` builders for the Servicing Orchestrator."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from bank.common.approval import verify_approval_token
from bank.common.clients.control_plane import ApprovalRecordModel
from bank.common.keys import REPO_ROOT
from bank.common.servicing import ServiceResult
from bank.orchestrator.models import ApprovalCardView, StepOutcome
from bank.orchestrator.templates import format_insufficient_funds_prompt

_DISCLOSURE_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _load_trusted_disclosure(disclosure_id: str | None) -> dict[str, Any]:
    """Load bank-owned disclosure markdown by policy ID; never forward specialist display dicts."""
    if not disclosure_id or not _DISCLOSURE_SLUG_RE.fullmatch(disclosure_id):
        return {}
    path = REPO_ROOT / "config" / "disclosures" / f"{disclosure_id}.md"
    if not path.is_file():
        return {}
    return {
        "disclosure_id": disclosure_id,
        "disclosure": path.read_text(encoding="utf-8").strip(),
    }

VENDOR_UNAVAILABLE_CODES: frozenset[str] = frozenset(
    {
        "vendor_suspended",
        "vendor_unavailable",
        "vendor_not_approved",
        "vendor_not_registered",
    }
)

BLOCKED_PREPARE_CODES: frozenset[str] = frozenset(
    {
        "account_not_found_or_closed",
        "payout_account_not_on_file",
        "card_not_found",
    }
)


def build_approval_card_outcome(
    *,
    prep_res: ServiceResult,
    approval: ApprovalRecordModel,
    agent_name: str,
    agent_url: str,
    skill: str,
    task_id: str,
    request_id: str,
    prepared_values: dict[str, Any],
) -> StepOutcome:
    """Build the customer-facing `awaiting_approval` outcome and card payload."""
    card = ApprovalCardView(
        approval_id=approval.approval_id,
        request_id=request_id,
        specialist=agent_name,
        action=skill,
        values=prepared_values,
        values_hash=approval.values_hash,
        required_steps=approval.required_steps,
        completed_steps=approval.completed_steps,
        reasons=approval.reasons,
        disclosure=approval.disclosure,
        callback_required=approval.callback_required,
        display=_load_trusted_disclosure(approval.disclosure),
        facts=prep_res.facts or {},
    )
    return StepOutcome(
        phase="awaiting_approval",
        skill=skill,
        agent_name=agent_name,
        agent_url=agent_url,
        specialist_task_id=task_id,
        prepared_values=prepared_values,
        approval=approval,
        approval_card=card,
        message=f"Please review and approve {skill.replace('_', ' ')}.",
    )


def build_insufficient_funds_outcome(
    *,
    prep_res: ServiceResult,
    agent_name: str,
    agent_url: str,
    skill: str,
    task_id: str,
    effective_values: dict[str, Any],
) -> StepOutcome:
    """Convert an `insufficient_funds` prepare refusal into a guided retry prompt."""
    facts = prep_res.facts or {}
    avail = str(facts.get("available_balance") or "0.00")
    handle = str(facts.get("account_handle") or "your account")
    sugg = str(facts["suggested_amount"]) if facts.get("suggested_amount") else None
    question = prep_res.question or format_insufficient_funds_prompt(
        available_balance=avail, account_handle=handle, suggested_amount=sugg
    )
    return StepOutcome(
        phase="input_required",
        code="insufficient_funds",
        skill=skill,
        agent_name=agent_name,
        agent_url=agent_url,
        specialist_task_id=task_id,
        question=question,
        values=effective_values,
        result=prep_res,
    )


def attach_approval_jti_to_receipt(
    *,
    receipt: Mapping[str, Any],
    agent_name: str,
    skill: str,
    values: dict[str, Any],
    approval_token: str | None,
) -> dict[str, Any]:
    """Attach the verified `approval_jti` claim to a vendor receipt before recording."""
    receipt_data = dict(receipt)
    if approval_token and not receipt_data.get("approval_jti"):
        appr_claims = verify_approval_token(
            approval_token,
            expected_aud=agent_name,
            expected_act=skill,
            expected_values=values,
        )
        receipt_data["approval_jti"] = appr_claims.jti
    return receipt_data
