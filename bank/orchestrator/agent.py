"""Google ADK `LlmAgent` factory for the Orchestrator (`:8100`, Build Plan §4)."""

from __future__ import annotations

import os

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm

from bank.common.llm import build_litellm_model
from bank.orchestrator.toolset import ServicingToolset
from model_gateway.custom_auth import RevokedKeyCache
from model_gateway.scripted import ScriptedGatewayLlm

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
) -> LlmAgent:
    """Construct the Orchestrator ADK `LlmAgent` wired to `ServicingToolset`."""
    if llm is not None:
        active_llm: BaseLlm = llm
    elif os.getenv("FS_MODEL_PROVIDER", "scripted").lower() == "litellm":
        active_llm = build_litellm_model("orchestrator")
    else:
        active_llm = ScriptedGatewayLlm(
            agent_name="orchestrator",
            records_client=toolset.records_client,
            revoked_cache=RevokedKeyCache(control_plane_client=toolset.cp_client),
        )

    return LlmAgent(
        name="orchestrator",
        model=active_llm,
        instruction=ORCHESTRATOR_INSTRUCTION,
        tools=[toolset],
    )
