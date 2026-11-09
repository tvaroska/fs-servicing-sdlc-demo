"""Google ADK `LlmAgent` for the Address Change specialist (`:8201`, Build Plan §5.1, Pass E1)."""

from __future__ import annotations

import os
import re
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.tool_context import ToolContext
from google.genai import types as genai_types

from bank.common.approval import ApprovalTokenError, verify_approval_token
from bank.common.clients import CoreClient, EgressClient, ServiceClientError
from bank.common.identity import IdentityTokenError, verify_identity_token
from bank.common.servicing import ServiceResult
from specialists.address_change.address_check import (
    AddressVerifier,
    FixtureVerifier,
    UspsVerifier,
)

FOLLOWUP_QUESTION = (
    "Is there an apartment number, and should we keep your mailing PO Box or replace it too?"
)
_APT_RE = re.compile(r"\b(?:apt\.?|apartment|unit|suite|ste\.?|#)\s*([A-Za-z0-9-]+)", re.IGNORECASE)


def _validate_input_types(values: dict[str, Any]) -> ServiceResult | None:
    for field_name in ("street", "city", "state", "zip_code"):
        val = values.get(field_name)
        if val is not None and not isinstance(val, str):
            return ServiceResult(
                status="refused",
                code="invalid_input_type",
                errors=[f"{field_name} must be a string (got {type(val).__name__})"],
            )
    raw_street = values.get("street")
    if isinstance(raw_street, str) and not raw_street.strip():
        return ServiceResult(
            status="refused",
            code="missing_street",
            errors=["street must be a non-empty string"],
        )
    return None


def _parse_followup_reply(user_text: str, current_street: str) -> tuple[str, bool]:
    lower = user_text.lower()
    replace_mailing = "replace" in lower and "keep" not in lower
    updated_street = current_street
    if "no apt" not in lower and "no apartment" not in lower and "none" not in lower:
        match = _APT_RE.search(user_text)
        if match:
            apt_num = match.group(1)
            if f"apt {apt_num}".lower() not in current_street.lower():
                updated_street = f"{current_street} Apt {apt_num}"
    return updated_street, replace_mailing


class AddressChangeDefaultLlm(BaseLlm):
    """Deterministic `BaseLlm` driving the ADK `LlmAgent` address-change tools."""

    model: str = "address-change-default"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        last_fn_name: str | None = None
        last_fn_resp: dict[str, Any] | None = None
        last_user_text = ""

        for content in llm_request.contents or []:
            for part in content.parts or []:
                if part.text and getattr(content, "role", "") == "user":
                    last_user_text = part.text

        if llm_request.contents:
            for part in llm_request.contents[-1].parts or []:
                if part.function_response is not None:
                    last_fn_name = part.function_response.name
                    last_fn_resp = dict(part.function_response.response or {})

        is_execute = "mode=execute" in last_user_text

        if is_execute:
            if last_fn_name == "submit_change" and last_fn_resp is not None:
                status = str(last_fn_resp.get("status") or "completed")
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[genai_types.Part.from_text(text=status)],
                    )
                )
                return
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[
                        genai_types.Part.from_function_call(
                            name="submit_change",
                            args={},
                        )
                    ],
                )
            )
            return

        if last_fn_name is None:
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[
                        genai_types.Part.from_function_call(
                            name="check_address",
                            args={},
                        )
                    ],
                )
            )
            return

        if last_fn_name == "check_address" and last_fn_resp is not None:
            if not last_fn_resp.get("valid", False):
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[
                            genai_types.Part.from_text(
                                text=str(last_fn_resp.get("reason") or "Invalid address")
                            )
                        ],
                    )
                )
                return
            if last_fn_resp.get("needs_followup", False):
                yield LlmResponse(
                    content=genai_types.Content(
                        role="model",
                        parts=[genai_types.Part.from_text(text=FOLLOWUP_QUESTION)],
                    )
                )
                return
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[
                        genai_types.Part.from_function_call(
                            name="propose_change",
                            args={
                                "street": str(last_fn_resp.get("street") or ""),
                                "city": str(last_fn_resp.get("city") or ""),
                                "state": str(last_fn_resp.get("state") or ""),
                                "zip_code": str(last_fn_resp.get("zip_code") or ""),
                                "replace_mailing": bool(last_fn_resp.get("replace_mailing", False)),
                            },
                        )
                    ],
                )
            )
            return

        yield LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text="ready")],
            )
        )


def build_address_change_agent(
    *,
    verifier: AddressVerifier | None = None,
    core_client: CoreClient | httpx.AsyncClient | None = None,
    core_url: str | None = None,
    egress_client: EgressClient | httpx.AsyncClient | None = None,
    egress_url: str | None = None,
    llm: BaseLlm | None = None,
) -> LlmAgent:
    """Build the ADK `LlmAgent` for address validation, follow-ups, and Core Banking submission."""
    core_typed = CoreClient.coerce(
        core_client, base_url=core_url, caller_agent="address_change"
    )
    egress_typed: EgressClient | None = (
        EgressClient.coerce(
            egress_client, base_url=egress_url, caller_agent="address_change"
        )
        if (egress_client is not None or egress_url or os.getenv("FS_EGRESS_URL"))
        else None
    )
    mode_env = os.getenv("FS_ADDRESS_VERIFIER", "fixture").lower()
    active_verifier: AddressVerifier = verifier or (
        UspsVerifier(egress_client=egress_typed) if mode_env == "usps" else FixtureVerifier()
    )
    proposals: dict[str, dict[str, Any]] = {}

    def _before_agent(callback_context: CallbackContext) -> genai_types.Content | None:
        st: Any = callback_context.state
        st["service_result"] = None
        vals = dict(st.get("values") or {})

        user_reply = str(vals.get("user_text") or "").strip()
        if st.get("awaiting_followup") and user_reply:
            checked = dict(st.get("checked_address") or {})
            base_street = str(checked.get("street") or vals.get("street") or "")
            upd_street, rep_mail = _parse_followup_reply(user_reply, base_street)
            checked["street"] = upd_street
            st["checked_address"] = checked
            st["replace_mailing"] = rep_mail
            st["followup_answered"] = True
            st["awaiting_followup"] = False
            vals["street"] = upd_street
            vals["city"] = checked.get("city", "")
            vals["state"] = checked.get("state", "")
            vals["zip_code"] = checked.get("zip_code", "")
            vals["replace_mailing"] = rep_mail
            st["values"] = vals
            return None

        type_err = _validate_input_types(vals)
        if type_err is not None:
            st["service_result"] = type_err.model_dump(mode="json", exclude_none=True)
            return genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=type_err.errors[0])],
            )
        return None

    async def check_address(
        street: str = "",
        city: str = "",
        state: str = "",
        zip_code: str = "",
        tool_context: ToolContext | None = None,
    ) -> dict[str, Any]:
        """Verify and standardize the requested address via FixtureVerifier or USPS v3."""
        st: Any = tool_context.state if tool_context is not None else {}
        vals = dict(st.get("values") or {})
        meta = dict(st.get("meta") or {})
        raw_street = street or str(vals.get("street") or "")
        raw_city = city or str(vals.get("city") or "")
        raw_state = state or str(vals.get("state") or "")
        raw_zip = zip_code or str(vals.get("zip_code") or "")

        res = await active_verifier.verify(
            street=raw_street,
            city=raw_city,
            state=raw_state,
            zip_code=raw_zip,
            request_id=str(meta.get("request_id") or "req_addr"),
            conversation_id=str(meta.get("conversation_id") or "conv_addr"),
        )
        if not res.valid:
            refused = ServiceResult(
                status="refused",
                code="invalid_address",
                errors=[res.reason or "Address verification failed"],
            )
            st["service_result"] = refused.model_dump(mode="json", exclude_none=True)
            return {"valid": False, "reason": res.reason}

        prev_checked = dict(st.get("checked_address") or {})
        was_corrected = bool(res.corrected or prev_checked.get("corrected"))
        merged_changes = list(prev_checked.get("changes") or [])
        for ch in res.changes:
            if ch not in merged_changes:
                merged_changes.append(ch)
        checked = {
            "street": res.street,
            "city": res.city,
            "state": res.state,
            "zip_code": res.zip_code,
            "corrected": was_corrected,
            "changes": merged_changes,
        }
        st["checked_address"] = checked

        explicit_followup_done = (
            bool(st.get("followup_answered"))
            or "replace_mailing" in vals
            or bool(vals.get("apartment_confirmed"))
            or bool(vals.get("confirmed"))
        )
        if not explicit_followup_done:
            st["awaiting_followup"] = True
            return {
                **checked,
                "valid": True,
                "needs_followup": True,
            }

        replace_mailing = bool(vals.get("replace_mailing", st.get("replace_mailing", False)))
        return {
            **checked,
            "valid": True,
            "needs_followup": False,
            "replace_mailing": replace_mailing,
        }

    async def propose_change(
        street: str,
        city: str,
        state: str,
        zip_code: str,
        replace_mailing: bool = False,
        tool_context: ToolContext | None = None,
    ) -> dict[str, Any]:
        """Store the verified address proposal on the task and return `status='ready'`."""
        st: Any = tool_context.state if tool_context is not None else {}
        checked = dict(st.get("checked_address") or {})
        meta = dict(st.get("meta") or {})
        final_street = str(checked.get("street") or street)
        final_city = str(checked.get("city") or city)
        final_state = str(checked.get("state") or state)
        final_zip = str(checked.get("zip_code") or zip_code)
        final_replace = bool(st.get("replace_mailing", replace_mailing))

        proposed_values: dict[str, Any] = {
            "street": final_street,
            "city": final_city,
            "state": final_state,
            "zip_code": final_zip,
            "replace_mailing": final_replace,
        }
        st["proposed_values"] = proposed_values

        task_id = str(meta.get("task_id") or "")
        if task_id:
            proposals[f"task:{task_id}"] = dict(proposed_values)
        id_tok = str(meta.get("identity_token") or "")
        if id_tok:
            try:
                claims = verify_identity_token(id_tok)
                proposals[f"cust:{claims.sub}"] = dict(proposed_values)
            except IdentityTokenError:
                pass

        facts = {
            "corrected": bool(checked.get("corrected", False)),
            "changes": list(checked.get("changes") or []),
        }
        ready = ServiceResult(
            status="ready",
            values=proposed_values,
            facts=facts,
            display={
                "action": "Update primary address",
                "new_address": f"{final_street}, {final_city}, {final_state} {final_zip}",
                "replace_mailing": final_replace,
                "corrected": facts["corrected"],
                "changes": facts["changes"],
            },
        )
        out = ready.model_dump(mode="json", exclude_none=True)
        st["service_result"] = out
        return out

    async def submit_change(
        approval_token: str = "",
        tool_context: ToolContext | None = None,
    ) -> dict[str, Any]:
        """Verify stored proposal and approval token, then submit change via `CoreClient`."""
        st: Any = tool_context.state if tool_context is not None else {}
        vals = dict(st.get("values") or {})
        meta = dict(st.get("meta") or {})

        identity_token = str(meta.get("identity_token") or "")
        try:
            id_claims = verify_identity_token(identity_token, expected_role="customer")
        except IdentityTokenError as exc:
            refused = ServiceResult(
                status="refused",
                code="invalid_identity_token",
                errors=[str(exc)],
            )
            out = refused.model_dump(mode="json", exclude_none=True)
            st["service_result"] = out
            return out

        task_id = str(meta.get("task_id") or "")
        stored_proposal = (
            st.get("proposed_values")
            or proposals.get(f"task:{task_id}")
            or proposals.get(f"cust:{id_claims.sub}")
        )
        exec_values = {
            "street": str(vals.get("street") or ""),
            "city": str(vals.get("city") or ""),
            "state": str(vals.get("state") or ""),
            "zip_code": str(vals.get("zip_code") or ""),
            "replace_mailing": bool(vals.get("replace_mailing", False)),
        }
        if stored_proposal is not None:
            for k in ("street", "city", "state", "zip_code", "replace_mailing"):
                if k in stored_proposal and exec_values.get(k) != stored_proposal.get(k):
                    refused = ServiceResult(
                        status="refused",
                        code="proposal_values_mismatch",
                        errors=[
                            f"Execute value for {k!r} ({exec_values.get(k)!r}) does not match "
                            f"prepared proposal ({stored_proposal.get(k)!r})"
                        ],
                    )
                    out = refused.model_dump(mode="json", exclude_none=True)
                    st["service_result"] = out
                    return out

        appr_tok = approval_token or str(meta.get("approval_token") or "")
        try:
            verify_approval_token(
                appr_tok,
                expected_aud="address_change",
                expected_sub=id_claims.sub,
                expected_act="address_change",
                expected_values=exec_values,
                expected_step="address_change",
            )
        except ApprovalTokenError as exc:
            refused = ServiceResult(
                status="refused",
                code="invalid_approval_token",
                errors=[str(exc)],
            )
            out = refused.model_dump(mode="json", exclude_none=True)
            st["service_result"] = out
            return out

        request_id = str(meta.get("request_id") or "req_addr")
        try:
            receipt_model = await core_typed.update_customer_address(
                id_claims.sub,
                street=str(exec_values["street"]),
                city=str(exec_values["city"]),
                state=str(exec_values["state"]),
                zip_code=str(exec_values["zip_code"]),
                replace_mailing=bool(exec_values["replace_mailing"]),
                identity_token=identity_token,
                approval_token=appr_tok,
                idempotency_step="address_change",
                request_id=request_id,
                agent_name="address_change",
            )
        except ServiceClientError as exc:
            refused = ServiceResult(
                status="refused",
                code=exc.code or "core_address_refused",
                errors=[exc.message],
            )
            out = refused.model_dump(mode="json", exclude_none=True)
            st["service_result"] = out
            return out

        receipt = receipt_model.model_dump(mode="json")
        completed = ServiceResult(
            status="completed",
            values=exec_values,
            receipt=receipt,
            display={
                "new_address": (
                    f"{exec_values['street']}, {exec_values['city']}, "
                    f"{exec_values['state']} {exec_values['zip_code']}"
                ),
            },
        )
        out = completed.model_dump(mode="json", exclude_none=True)
        st["service_result"] = out
        return out

    active_llm: BaseLlm = llm or AddressChangeDefaultLlm()
    return LlmAgent(
        name="address_change",
        model=active_llm,
        instruction=(
            "You are the Springfield Savings Address Change specialist. "
            "Always run check_address first, ask follow-ups when needed, "
            "call propose_change in prepare mode, and call submit_change in execute mode."
        ),
        tools=[check_address, propose_change, submit_change],
        before_agent_callback=_before_agent,
    )
