"""Google ADK `LlmAgent` factory for the Orchestrator (`:8100`, Build Plan §4)."""

from __future__ import annotations

import httpx
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm

from bank.common.adk.llm import build_litellm_model
from bank.orchestrator.toolset import ServicingToolset

ORCHESTRATOR_INSTRUCTION = (
    "You are the Springfield Savings Digital Servicing Assistant.\n\n"
    "Guidelines:\n"
    "1. Help the signed-in customer with address changes, mail holds, account closures, "
    "new accounts, and card services using only the approved tools in your toolset.\n"
    "2. When a customer asks for multiple actions in one message (for example, moving: "
    "updating address, placing a mail hold, and closing an account), call all relevant tools "
    "in the same turn so the orchestrator can order and execute the plan.\n"
    "3. Never ask for or invent internal customer IDs or full account numbers; use the "
    "customer's 4-digit account and card handles.\n"
)


def build_orchestrator_agent(
    *,
    toolset: ServicingToolset,
    llm: BaseLlm | None = None,
    gateway_url: str | None = None,
    gateway_http_client: httpx.AsyncClient | None = None,
) -> LlmAgent:
    """Construct the Orchestrator ADK `LlmAgent` wired to `ServicingToolset`."""
    active_llm: BaseLlm = llm or build_litellm_model(
        "orchestrator",
        gateway_url=gateway_url,
        gateway_http_client=gateway_http_client,
    )

    return LlmAgent(
        name="orchestrator",
        model=active_llm,
        static_instruction=ORCHESTRATOR_INSTRUCTION,
        tools=[toolset],
    )
