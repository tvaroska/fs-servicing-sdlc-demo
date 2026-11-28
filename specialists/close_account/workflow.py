"""Google ADK `Workflow` + `FunctionNode` steps for `close_account` (`:8204`, `ADR-008`)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
from google.adk.agents.context import Context
from google.adk.workflow import START, FunctionNode, Workflow

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.clients import CoreClient, ServiceClientError
from bank.common.identity import (
    AGENT_OR_BANK_AUDIENCES,
    IdentityTokenError,
    verify_identity_token,
)
from bank.common.money import MoneyError, format_money, parse_money
from bank.common.servicing import ServiceResult

VALID_REASONS: frozenset[str] = frozenset({"voluntary", "dormant", "fraud"})


def _match_account(
    accounts: list[dict[str, Any]],
    handles_accounts: list[dict[str, Any]],
    ref: str,
) -> dict[str, Any] | None:
    clean = ref.strip()
    if not clean:
        return None
    handle_to_id = {
        str(h.get("handle") or "").lower(): str(h.get("account_id") or "") for h in handles_accounts
    }
    target_id = handle_to_id.get(clean.lower(), clean)
    for acc in accounts:
        acc_id = str(acc.get("account_id") or "")
        if acc_id.lower() == target_id.lower():
            return acc
        last4 = acc_id[-4:] if len(acc_id) >= 4 else acc_id
        acc_type = str(acc.get("type") or "").lower()
        synthetic_handle = f"{acc_type} ending {last4}"
        if clean.lower() == synthetic_handle:
            return acc
    return None


def _get_jti_run(ctx: Context) -> dict[str, Any]:
    jti = str(ctx.state.get("current_jti") or "")
    runs = dict(ctx.state.get("runs_by_jti") or {})
    return dict(runs.get(jti) or {})


def _save_jti_run(ctx: Context, run: dict[str, Any]) -> None:
    jti = str(ctx.state.get("current_jti") or "")
    runs = dict(ctx.state.get("runs_by_jti") or {})
    runs[jti] = dict(run)
    ctx.state["runs_by_jti"] = runs


async def _compensate_failed_close(
    core_typed: CoreClient,
    *,
    run: dict[str, Any],
    approved_values: dict[str, Any],
    identity_tok: str,
    appr_tok: str,
    request_id: str,
    failure_msg: str,
) -> dict[str, Any]:
    comp_receipt: dict[str, Any] | None = None
    comp_attempted = False
    comp_err_msg = ""
    amount_dec = Decimal(str(approved_values["amount"]))
    if run.get("transfer_done") and amount_dec > Decimal("0.00"):
        comp_attempted = True
        try:
            comp_model = await core_typed.transfer_between_accounts(
                str(approved_values["payout_account_id"]),
                to_account_id=str(approved_values["account_id"]),
                amount=str(approved_values["amount"]),
                reason=str(approved_values["reason"]),
                identity_token=identity_tok,
                approval_token=appr_tok,
                idempotency_step="compensate_transfer",
                request_id=request_id,
                agent_name="close_account",
            )
            comp_receipt = comp_model.model_dump(mode="json")
        except ServiceClientError as comp_exc:
            comp_receipt = None
            comp_err_msg = comp_exc.message
    uncompensated = comp_attempted and comp_receipt is None
    return ServiceResult(
        status="refused",
        code="close_failed_uncompensated" if uncompensated else "close_failed_compensated",
        errors=(
            [
                f"Account close failed ({failure_msg}) and transfer reversal failed "
                f"({comp_err_msg}); specialist reconciliation required."
            ]
            if uncompensated
            else [failure_msg]
        ),
        receipt=run.get("transfer_receipt") if uncompensated else None,
        facts={
            "compensated": not uncompensated and comp_receipt is not None,
            "compensation_receipt": comp_receipt,
            "handoff_required": uncompensated,
            "failed_step": "compensate_transfer" if uncompensated else "close_account",
        },
    ).model_dump(mode="json", exclude_none=True)


def build_close_account_workflow(
    *,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
) -> Workflow:
    """Build the 4-node ADK `Workflow` (`verify_token -> transfer -> close -> cancel_card`)."""
    core_typed = CoreClient.coerce(core_client, base_url=core_url, caller_agent="close_account")

    async def step_verify_or_prepare(ctx: Context) -> dict[str, Any]:
        ctx.state["service_result"] = None
        ctx.state["workflow_halted"] = False

        mode = str(ctx.state.get("mode") or "prepare")
        values = dict(ctx.state.get("values") or {})
        meta = dict(ctx.state.get("meta") or {})
        request_id = str(meta.get("request_id") or "req_close")
        identity_token = str(meta.get("identity_token") or "")

        try:
            id_claims = verify_identity_token(
                identity_token,
                expected_role="customer",
                expected_audience=AGENT_OR_BANK_AUDIENCES,
            )
        except IdentityTokenError as exc:
            res = ServiceResult(
                status="refused",
                code="invalid_identity_token",
                errors=[str(exc)],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        customer_id = id_claims.sub
        ctx.state["customer_id"] = customer_id

        reason = str(values.get("reason") or "voluntary").strip().lower()
        if reason not in VALID_REASONS:
            res = ServiceResult(
                status="refused",
                code="invalid_reason",
                errors=[
                    f"Invalid closure reason {reason!r}; must be one of {sorted(VALID_REASONS)}"
                ],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        try:
            facts_data = await core_typed.get_customer_facts(
                customer_id,
                identity_token=identity_token,
                request_id=request_id,
                agent_name="close_account",
            )
        except ServiceClientError as exc:
            res = ServiceResult(
                status="refused",
                code="customer_facts_unavailable",
                errors=[f"Unable to load customer facts: {exc.message}"],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        accounts = list(facts_data.accounts)
        handles_accounts = list(facts_data.handles.accounts_by_handle.values())

        account_ref = str(values.get("account_id") or values.get("account") or "")
        target_acc = _match_account(accounts, handles_accounts, account_ref)
        if target_acc is None or target_acc.get("status") != "open":
            res = ServiceResult(
                status="refused",
                code="account_not_found_or_closed",
                errors=[
                    f"Account {account_ref!r} is not an open account on file for {customer_id}"
                ],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        account_id = str(target_acc["account_id"])
        balance_dec = parse_money(target_acc["balance"], allow_zero=True, field_name="balance")
        balance_str = str(balance_dec)
        debit_card_token = target_acc.get("debit_card_token")

        payout_ref = str(
            values.get("payout_account_id") or values.get("payout_account") or ""
        ).strip()
        payout_acc: dict[str, Any] | None = None
        if payout_ref:
            payout_acc = _match_account(accounts, handles_accounts, payout_ref)
            if (
                payout_acc is None
                or payout_acc.get("status") != "open"
                or str(payout_acc["account_id"]) == account_id
            ):
                res = ServiceResult(
                    status="refused",
                    code="payout_account_not_on_file",
                    errors=[
                        f"Payout account {payout_ref!r} is not an eligible open account on file"
                    ],
                ).model_dump(mode="json", exclude_none=True)
                ctx.state["service_result"] = res
                ctx.state["workflow_halted"] = True
                return res
        elif balance_dec > Decimal("0.00"):
            for candidate in accounts:
                if candidate.get("status") == "open" and str(candidate["account_id"]) != account_id:
                    payout_acc = candidate
                    break
            if payout_acc is None:
                res = ServiceResult(
                    status="refused",
                    code="payout_account_required",
                    errors=["An open on-file payout account is required for non-zero balance"],
                ).model_dump(mode="json", exclude_none=True)
                ctx.state["service_result"] = res
                ctx.state["workflow_halted"] = True
                return res

        payout_account_id = str(payout_acc["account_id"]) if payout_acc else ""
        if mode == "execute" and "amount" in values:
            try:
                amount_str = str(
                    parse_money(values["amount"], allow_zero=True, field_name="amount")
                )
            except MoneyError:
                amount_str = balance_str
        else:
            amount_str = balance_str

        canonical_values: dict[str, Any] = {
            "account_id": account_id,
            "payout_account_id": payout_account_id,
            "amount": amount_str,
            "reason": reason,
        }
        address_changed_days = facts_data.address_changed_days

        if mode == "prepare":
            ready = ServiceResult(
                status="ready",
                values=canonical_values,
                facts={
                    "balance": amount_str,
                    "address_changed_days": address_changed_days,
                    "reason": reason,
                    "debit_card_token": debit_card_token,
                },
                display={
                    "action": f"Close {target_acc.get('type', 'account')} ({account_id})",
                    "balance_transfer": (
                        f"{format_money(amount_str)} to {payout_account_id}"
                        if Decimal(amount_str) > Decimal("0.00")
                        else "$0.00"
                    ),
                    "debit_card_to_cancel": debit_card_token,
                    "reason": reason,
                },
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = ready
            ctx.state["workflow_halted"] = True
            return ready

        appr_tok = str(meta.get("approval_token") or "")
        try:
            appr_claims = verify_approval_token(
                appr_tok,
                expected_aud="close_account",
                expected_sub=customer_id,
                expected_act="close_account",
                expected_values=canonical_values,
                expected_step="close",
            )
        except ApprovalTokenError as exc:
            res = ServiceResult(
                status="refused",
                code="invalid_approval_token",
                errors=[str(exc)],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        ctx.state["current_jti"] = appr_claims.jti
        ctx.state["approved_values"] = canonical_values
        ctx.state["approval_token"] = appr_tok
        ctx.state["debit_card_token"] = debit_card_token
        return {"verified": True}

    async def step_transfer(ctx: Context) -> dict[str, Any]:
        if ctx.state.get("workflow_halted"):
            return {"skipped": True}
        run = _get_jti_run(ctx)
        if run.get("transfer_done"):
            return {"transfer_done": True}

        approved_values = dict(ctx.state["approved_values"])
        amount_dec = Decimal(str(approved_values["amount"]))
        if amount_dec <= Decimal("0.00"):
            run["transfer_done"] = True
            _save_jti_run(ctx, run)
            return {"transfer_done": True}

        meta = dict(ctx.state.get("meta") or {})
        try:
            rcpt_model = await core_typed.transfer_between_accounts(
                str(approved_values["account_id"]),
                to_account_id=str(approved_values["payout_account_id"]),
                amount=str(approved_values["amount"]),
                reason=str(approved_values["reason"]),
                identity_token=str(meta.get("identity_token") or ""),
                approval_token=str(ctx.state["approval_token"]),
                idempotency_step="transfer",
                request_id=str(meta.get("request_id") or "req_close"),
                agent_name="close_account",
            )
        except ServiceClientError as exc:
            res = ServiceResult(
                status="refused",
                code=exc.code or "transfer_failed",
                errors=[exc.message],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        run["transfer_done"] = True
        run["transfer_receipt"] = rcpt_model.model_dump(mode="json")
        _save_jti_run(ctx, run)
        return {"transfer_done": True}

    async def step_close(ctx: Context) -> dict[str, Any]:
        if ctx.state.get("workflow_halted"):
            return {"skipped": True}
        run = _get_jti_run(ctx)
        if run.get("close_done"):
            return {"close_done": True}

        approved_values = dict(ctx.state["approved_values"])
        meta = dict(ctx.state.get("meta") or {})
        identity_tok = str(meta.get("identity_token") or "")
        appr_tok = str(ctx.state["approval_token"])
        request_id = str(meta.get("request_id") or "req_close")

        close_failed = False
        failure_msg = "Account close failed"
        try:
            rcpt_model = await core_typed.close_account(
                str(approved_values["account_id"]),
                payout_account_id=str(approved_values["payout_account_id"]) or None,
                reason=str(approved_values["reason"]),
                identity_token=identity_tok,
                approval_token=appr_tok,
                idempotency_step="close",
                request_id=request_id,
                agent_name="close_account",
            )
            run["close_done"] = True
            run["close_receipt"] = rcpt_model.model_dump(mode="json")
            _save_jti_run(ctx, run)
        except (ServiceClientError, RuntimeError) as exc:
            close_failed = True
            failure_msg = exc.message if isinstance(exc, ServiceClientError) else str(exc)

        if close_failed:
            res = await _compensate_failed_close(
                core_typed,
                run=run,
                approved_values=approved_values,
                identity_tok=identity_tok,
                appr_tok=appr_tok,
                request_id=request_id,
                failure_msg=failure_msg,
            )
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        return {"close_done": True}

    async def step_cancel_debit_card(ctx: Context) -> dict[str, Any]:
        if ctx.state.get("workflow_halted"):
            return {"skipped": True}

        run = _get_jti_run(ctx)
        approved_values = dict(ctx.state["approved_values"])
        debit_card_token = ctx.state.get("debit_card_token")
        if debit_card_token and not run.get("card_cancel_done"):
            meta = dict(ctx.state.get("meta") or {})
            try:
                card_rcpt = await core_typed.cancel_card(
                    str(debit_card_token),
                    identity_token=str(meta.get("identity_token") or ""),
                    approval_token=str(ctx.state["approval_token"]),
                    idempotency_step="cancel_card",
                    request_id=str(meta.get("request_id") or "req_close"),
                    agent_name="close_account",
                )
                run["card_cancel_done"] = True
                run["card_cancel_receipt"] = card_rcpt.model_dump(mode="json")
                _save_jti_run(ctx, run)
            except ServiceClientError as exc:
                close_rcpt = dict(run.get("close_receipt") or {})
                transfer_rcpt = run.get("transfer_receipt")
                partial_res = ServiceResult(
                    status="refused",
                    code="card_cancel_failed_partial",
                    errors=[
                        f"Account closed, but linked debit card cancellation failed: {exc.message}"
                    ],
                    values=approved_values,
                    receipt={
                        **close_rcpt,
                        "transfer_receipt": transfer_rcpt,
                        "card_cancel_receipt": None,
                    },
                    facts={
                        "partial_failure": True,
                        "handoff_required": True,
                        "failed_step": "cancel_card",
                        "debit_card_token": debit_card_token,
                        "transferred_amount": approved_values["amount"],
                        "payout_account_id": approved_values["payout_account_id"],
                    },
                ).model_dump(mode="json", exclude_none=True)
                ctx.state["service_result"] = partial_res
                ctx.state["workflow_halted"] = True
                return partial_res

        close_receipt = dict(run.get("close_receipt") or {})
        transfer_receipt = run.get("transfer_receipt")
        card_receipt = run.get("card_cancel_receipt")
        combined_receipt = {
            **close_receipt,
            "transfer_receipt": transfer_receipt,
            "card_cancel_receipt": card_receipt,
        }
        completed = ServiceResult(
            status="completed",
            values=approved_values,
            receipt=combined_receipt,
            facts={
                "transferred_amount": approved_values["amount"],
                "payout_account_id": approved_values["payout_account_id"],
                "debit_card_cancelled": (
                    debit_card_token if run.get("card_cancel_done") else None
                ),
            },
            display={
                "closed_account_id": approved_values["account_id"],
                "transferred_amount": approved_values["amount"],
                "payout_account_id": approved_values["payout_account_id"],
                "debit_card_cancelled": debit_card_token,
            },
        ).model_dump(mode="json", exclude_none=True)
        ctx.state["service_result"] = completed
        return completed

    n_verify = FunctionNode(func=step_verify_or_prepare, name="verify_token")
    n_transfer = FunctionNode(func=step_transfer, name="transfer_balance")
    n_close = FunctionNode(func=step_close, name="close_account")
    n_cancel = FunctionNode(func=step_cancel_debit_card, name="cancel_debit_card")

    return Workflow(
        name="close_account_workflow",
        edges=[
            (START, n_verify),
            (n_verify, n_transfer),
            (n_transfer, n_close),
            (n_close, n_cancel),
        ],
    )
