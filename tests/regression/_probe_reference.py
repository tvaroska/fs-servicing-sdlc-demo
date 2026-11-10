"""Shared test harness and `ScriptedLlm` probes for the P1-P10 / C1-C2 regression suite (§7)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types
from pydantic import PrivateAttr

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.store import InMemoryBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.register_agents import register_all_internal_agents
from specialists.address_change.server import create_address_change_app
from specialists.close_account.server import create_close_account_app
from specialists.mail_hold.server import create_mail_hold_app
from tests.conftest import wired_model_gateway, wired_phone_egress


class ScriptedLlm(BaseLlm):
    """Deterministic `BaseLlm` that records every `LlmRequest` and replays scripted turns."""

    model: str = "scripted-probe"
    _steps: list[Callable[[LlmRequest], LlmResponse]] = PrivateAttr(default_factory=list)
    _requests: list[LlmRequest] = PrivateAttr(default_factory=list)
    _delay: float = PrivateAttr(default=0.0)

    def __init__(
        self,
        steps: list[Callable[[LlmRequest], LlmResponse]],
        *,
        delay: float = 0.0,
    ) -> None:
        super().__init__(model="scripted-probe")
        self._steps = list(steps)
        self._requests = []
        self._delay = delay

    @property
    def requests(self) -> list[LlmRequest]:
        return self._requests

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        self._requests.append(llm_request)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._steps:
            step = self._steps.pop(0)
            yield step(llm_request)
        else:
            yield LlmResponse(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part.from_text(text="Done.")],
                )
            )


def call_tool_step(name: str, args: dict[str, Any]) -> Callable[[LlmRequest], LlmResponse]:
    """Return a scripted LLM turn that emits a single `FunctionCall`."""

    def _step(_req: LlmRequest) -> LlmResponse:
        part = genai_types.Part.from_function_call(name=name, args=args)
        return LlmResponse(content=genai_types.Content(role="model", parts=[part]))

    return _step


def say_step(text: str) -> Callable[[LlmRequest], LlmResponse]:
    """Return a scripted LLM turn that emits a plain text response."""

    def _step(_req: LlmRequest) -> LlmResponse:
        return LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=text)],
            )
        )

    return _step


def flatten_request_texts(req: LlmRequest) -> str:
    """Concatenate all text and function response payloads across `LlmRequest.contents`."""
    chunks: list[str] = []
    for content in req.contents or []:
        for part in content.parts or []:
            if part.text:
                chunks.append(part.text)
            if part.function_response and part.function_response.response:
                chunks.append(str(part.function_response.response))
    return "\n".join(chunks)


def customer_headers(customer_id: str = "CUST001") -> dict[str, str]:
    """Return HTTP headers containing a signed customer identity token."""
    token = issue_identity_token(sub=customer_id, role="customer")
    return {HEADER_IDENTITY: token}


@dataclass
class ServicingTestStack:
    """ASGI HTTP wiring of Records, Control Plane, Core, Specialists, Orchestrator, and Channel."""

    records_store: RecordsStore
    control_plane_store: ControlPlaneStore
    core_store: CoreStore
    conversation_store: ConversationStore
    records_client: httpx.AsyncClient
    control_plane_client: httpx.AsyncClient
    core_client: httpx.AsyncClient
    orchestrator_client: httpx.AsyncClient
    channel_client: httpx.AsyncClient
    phone_client: httpx.AsyncClient
    orchestrator_app: Any


@asynccontextmanager
async def running_servicing_stack(
    tmp_path: Path,
    *,
    llm: BaseLlm | None = None,
    extra_specialists: dict[str, httpx.AsyncClient] | None = None,
) -> AsyncGenerator[ServicingTestStack, None]:
    """Spin up the full `bank/` + `specialists/` stack over `httpx.ASGITransport`."""
    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA),
        anchor_path=tmp_path / "anchors.log",
    )
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=InMemoryBackend(CONTROL_PLANE_METADATA))
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            core_store = CoreStore(
                backend=InMemoryBackend(CORE_METADATA),
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            conv_store = ConversationStore(backend=InMemoryBackend(CHANNEL_METADATA))
            await conv_store.initialize()

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                cp_store.records_client = rec_client
                cp_store.core_client = core_client
                await cp_store.initialize()
                await register_all_internal_agents(cp_store, apply_baseline=True)

                async with wired_model_gateway(
                    rec_client=rec_client, cp_client=cp_client
                ) as gw_client:
                    ac_app = create_address_change_app(
                    core_client=core_client,
                    records_client=rec_client,
                    gateway_http_client=gw_client,
                )
                mh_app = create_mail_hold_app(core_client=core_client, records_client=rec_client)
                ca_app = create_close_account_app(
                    core_client=core_client, records_client=rec_client
                )

                async with (
                    wired_phone_egress(
                        cp_client=cp_client,
                        rec_client=rec_client,
                        core_client=core_client,
                        cp_store=cp_store,
                    ) as (egress_client, phone_client),
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ac_app), base_url="http://address-change"
                    ) as ac_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=mh_app), base_url="http://mail-hold"
                    ) as mh_client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ca_app), base_url="http://close-account"
                    ) as ca_client,
                ):
                    specialist_clients: dict[str, httpx.AsyncClient] = {
                        "address_change": ac_client,
                        "mail_hold": mh_client,
                        "close_account": ca_client,
                    }
                    if extra_specialists:
                        specialist_clients.update(extra_specialists)

                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        egress_client=egress_client,
                        specialist_clients=specialist_clients,
                        llm=llm,
                        gateway_http_client=gw_client,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=orch_app), base_url="http://orchestrator"
                    ) as orch_client:
                        chan_app = create_channel_app(
                            store=conv_store,
                            orchestrator_http_client=orch_client,
                            control_plane_client=cp_client,
                            records_client=rec_client,
                        )
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=chan_app), base_url="http://channel"
                        ) as chan_client:
                            yield ServicingTestStack(
                                records_store=rec_store,
                                control_plane_store=cp_store,
                                core_store=core_store,
                                conversation_store=conv_store,
                                records_client=rec_client,
                                control_plane_client=cp_client,
                                core_client=core_client,
                                orchestrator_client=orch_client,
                                channel_client=chan_client,
                                phone_client=phone_client,
                                orchestrator_app=orch_app,
                            )

            await conv_store.close()
            await cp_store.close()
        await core_store.close()
    await rec_store.close()
