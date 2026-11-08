"""Google ADK `Workflow` + `FunctionNode` steps for `close_account` (`:8204`, `ADR-008`)."""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any

import httpx
from google.adk.agents.context import Context
from google.adk.workflow import START, FunctionNode, Workflow

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.ids import (
    HEADER_AGENT_KEY,
    HEADER_APPROVAL,
    HEADER_IDEMPOTENCY_STEP,
    HEADER_IDENTITY,
    HEADER_REQUEST_ID,
)
from bank.common.keys import load_agent_keys
from bank.common.money import MoneyError, format_money, parse_money
from bank.common.servicing import ServiceResult

DEFAULT_CORE_URL = "http://localhost:8020"
VALID_REASONS: frozenset[str] = frozenset({"voluntary", "dormant", "fraud"})


async def _core_get(
    path: str,
    *,
    headers: dict[str, str],
    core_client: httpx.AsyncClient | None,
    core_url: str | None,
) -> httpx.Response:
    base: str = core_url or os.getenv("FS_CORE_URL") or DEFAULT_CORE_URL
    if core_client is not None:
        return await core_client.get(path, headers=headers)
    async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
        return await client.get(path, headers=headers)


async def _core_post(
    path: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any],
    core_client: httpx.AsyncClient | None,
    core_url: str | None,
) -> httpx.Response:
    base: str = core_url or os.getenv("FS_CORE_URL") or DEFAULT_CORE_URL
    if core_client is not None:
        return await core_client.post(path, headers=headers, json=json_body)
    async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
        return await client.post(path, headers=headers, json=json_body)


def _match_account(
    accounts: list[dict[str, Any]],
    handles_accounts: list[dict[str, Any]],
    ref: str,
) -> dict[str, Any] | None:
    clean = ref.strip()
    if not clean:
        return None
    handle_to_id = {
        str(h.get("handle") or "").lower(): str(h.get("account_id") or "")
        for h in handles_accounts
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


def build_close_account_workflow(
    *,
    core_client: httpx.AsyncClient | None = None,
    core_url: str | None = None,
) -> Workflow:
    """Build the 4-node ADK `Workflow` (`verify_token -> transfer -> close -> cancel_card`)."""

    async def step_verify_or_prepare(ctx: Context) -> dict[str, Any]:
        ctx.state["service_result"] = None
        ctx.state["workflow_halted"] = False

        mode = str(ctx.state.get("mode") or "prepare")
        values = dict(ctx.state.get("values") or {})
        meta = dict(ctx.state.get("meta") or {})
        request_id = str(meta.get("request_id") or "req_close")
        identity_token = str(meta.get("identity_token") or "")

        try:
            id_claims = verify_identity_token(identity_token, expected_role="customer")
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

        agent_key = str(load_agent_keys()["close_account"]["key"])
        headers = {
            HEADER_AGENT_KEY: agent_key,
            HEADER_IDENTITY: identity_token,
            HEADER_REQUEST_ID: request_id,
        }
        facts_resp = await _core_get(
            f"/customers/{customer_id}/facts",
            headers=headers,
            core_client=core_client,
            core_url=core_url,
        )
        if facts_resp.status_code != 200:
            res = ServiceResult(
                status="refused",
                code="customer_facts_unavailable",
                errors=[f"Unable to load customer facts ({facts_resp.status_code})"],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        facts_data = facts_resp.json()
        accounts: list[dict[str, Any]] = list(facts_data.get("accounts") or [])
        handles_accounts: list[dict[str, Any]] = list(
            (facts_data.get("handles") or {}).get("accounts") or []
        )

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
                if (
                    candidate.get("status") == "open"
                    and str(candidate["account_id"]) != account_id
                ):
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
        address_changed_days = int(facts_data.get("address_changed_days") or 0)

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
            verify_approval_token(
                appr_tok,
                expected_aud="close_account",
                expected_sub=customer_id,
                expected_act="close_account",
                expected_values=canonical_values,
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

        ctx.state["approved_values"] = canonical_values
        ctx.state["approval_token"] = appr_tok
        ctx.state["debit_card_token"] = debit_card_token
        ctx.state["simulate_close_failure"] = bool(values.get("simulate_close_failure", False))
        return {"verified": True}

    async def step_transfer(ctx: Context) -> dict[str, Any]:
        if ctx.state.get("workflow_halted"):
            return {"skipped": True}
        if ctx.state.get("transfer_done"):
            return {"transfer_done": True}

        approved_values = dict(ctx.state["approved_values"])
        amount_dec = Decimal(str(approved_values["amount"]))
        if amount_dec <= Decimal("0.00"):
            ctx.state["transfer_done"] = True
            return {"transfer_done": True}

        meta = dict(ctx.state.get("meta") or {})
        headers = {
            HEADER_AGENT_KEY: str(load_agent_keys()["close_account"]["key"]),
            HEADER_IDENTITY: str(meta.get("identity_token") or ""),
            HEADER_APPROVAL: str(ctx.state["approval_token"]),
            HEADER_IDEMPOTENCY_STEP: "transfer",
            HEADER_REQUEST_ID: str(meta.get("request_id") or "req_close"),
        }
        resp = await _core_post(
            f"/accounts/{approved_values['account_id']}/transfer",
            headers=headers,
            json_body={
                "to_account_id": approved_values["payout_account_id"],
                "amount": approved_values["amount"],
                "expected_action": "close_account",
                "approved_values": approved_values,
            },
            core_client=core_client,
            core_url=core_url,
        )
        if resp.status_code != 200:
            body = (
                resp.json()
                if resp.headers.get("content-type", "").startswith("application/json")
                else {}
            )
            res = ServiceResult(
                status="refused",
                code=str(body.get("code") or "transfer_failed"),
                errors=[
                    str(body.get("message") or f"Balance transfer failed ({resp.status_code})")
                ],
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        ctx.state["transfer_done"] = True
        ctx.state["transfer_receipt"] = resp.json()
        return {"transfer_done": True}

    async def step_close(ctx: Context) -> dict[str, Any]:
        if ctx.state.get("workflow_halted"):
            return {"skipped": True}
        if ctx.state.get("close_done"):
            return {"close_done": True}

        approved_values = dict(ctx.state["approved_values"])
        meta = dict(ctx.state.get("meta") or {})
        headers_base = {
            HEADER_AGENT_KEY: str(load_agent_keys()["close_account"]["key"]),
            HEADER_IDENTITY: str(meta.get("identity_token") or ""),
            HEADER_APPROVAL: str(ctx.state["approval_token"]),
            HEADER_REQUEST_ID: str(meta.get("request_id") or "req_close"),
        }

        close_failed = False
        failure_msg = "Account close failed"
        if ctx.state.get("simulate_close_failure"):
            close_failed = True
            failure_msg = "Simulated failure during account close step"
        else:
            resp = await _core_post(
                f"/accounts/{approved_values['account_id']}/close",
                headers={**headers_base, HEADER_IDEMPOTENCY_STEP: "close"},
                json_body={
                    "payout_account_id": approved_values["payout_account_id"],
                    "reason": approved_values["reason"],
                    "approved_values": approved_values,
                },
                core_client=core_client,
                core_url=core_url,
            )
            if resp.status_code != 200:
                close_failed = True
                body = (
                    resp.json()
                    if resp.headers.get("content-type", "").startswith("application/json")
                    else {}
                )
                failure_msg = str(
                    body.get("message") or f"Account close failed ({resp.status_code})"
                )
            else:
                ctx.state["close_done"] = True
                ctx.state["close_receipt"] = resp.json()

        if close_failed:
            comp_receipt: dict[str, Any] | None = None
            amount_dec = Decimal(str(approved_values["amount"]))
            if ctx.state.get("transfer_done") and amount_dec > Decimal("0.00"):
                comp_resp = await _core_post(
                    f"/accounts/{approved_values['payout_account_id']}/transfer",
                    headers={**headers_base, HEADER_IDEMPOTENCY_STEP: "compensate_transfer"},
                    json_body={
                        "to_account_id": approved_values["account_id"],
                        "amount": approved_values["amount"],
                        "expected_action": "close_account",
                        "approved_values": approved_values,
                    },
                    core_client=core_client,
                    core_url=core_url,
                )
                if comp_resp.status_code == 200:
                    comp_receipt = comp_resp.json()
            res = ServiceResult(
                status="refused",
                code="close_failed_compensated",
                errors=[failure_msg],
                facts={
                    "compensated": comp_receipt is not None,
                    "compensation_receipt": comp_receipt,
                },
            ).model_dump(mode="json", exclude_none=True)
            ctx.state["service_result"] = res
            ctx.state["workflow_halted"] = True
            return res

        return {"close_done": True}

    async def step_cancel_debit_card(ctx: Context) -> dict[str, Any]:
        if ctx.state.get("workflow_halted"):
            return {"skipped": True}

        approved_values = dict(ctx.state["approved_values"])
        debit_card_token = ctx.state.get("debit_card_token")
        if debit_card_token and not ctx.state.get("card_cancel_done"):
            meta = dict(ctx.state.get("meta") or {})
            headers = {
                HEADER_AGENT_KEY: str(load_agent_keys()["close_account"]["key"]),
                HEADER_IDENTITY: str(meta.get("identity_token") or ""),
                HEADER_APPROVAL: str(ctx.state["approval_token"]),
                HEADER_IDEMPOTENCY_STEP: "cancel_card",
                HEADER_REQUEST_ID: str(meta.get("request_id") or "req_close"),
            }
            resp = await _core_post(
                f"/cards/{debit_card_token}/cancel",
                headers=headers,
                json_body={
                    "expected_action": "close_account",
                    "approved_values": approved_values,
                },
                core_client=core_client,
                core_url=core_url,
            )
            if resp.status_code == 200:
                ctx.state["card_cancel_done"] = True
                ctx.state["card_cancel_receipt"] = resp.json()

        close_receipt = dict(ctx.state.get("close_receipt") or {})
        transfer_receipt = ctx.state.get("transfer_receipt")
        card_receipt = ctx.state.get("card_cancel_receipt")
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
                    debit_card_token if ctx.state.get("card_cancel_done") else None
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
