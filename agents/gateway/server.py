"""Channel Gateway — decouples channel connectivity from the command agent.

Receives messages from any channel (web, Slack, email, SMS), resolves the
customer identity, and forwards to the command agent. Routes responses back
to the originating channel.

Supports multiple concurrent sessions per customer. Session resolution uses
explicit task_id, channel-native threading, or defaults to creating a new
session.
"""

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from agents.common.logging import setup_logging

from .a2a_client import A2AClient
from .identity import IdentityResolver
from .response_router import ResponseRouter

setup_logging("gateway")
logger = logging.getLogger(__name__)

PORT = 8300


class GatewayRequest(BaseModel):
    """Incoming request to the gateway from any channel."""

    text: str
    channel: str = "web"
    channel_user_id: str
    message_id: str = ""
    thread_id: str = ""  # channel-native thread ID (Slack thread_ts, email In-Reply-To)
    task_id: str | None = None  # explicit session follow-up (from UI)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Form submission fields (passed through to command agent)
    input_mode: str = "text"
    workflow_type: str | None = None
    form_data: dict[str, Any] | None = None


class GatewayResponse(BaseModel):
    """Response returned to the channel."""

    response: str
    status: str = "completed"
    channel: str
    customer_id: str
    task_id: str
    approval_form: dict[str, Any] | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.identity = IdentityResolver()
    app.state.router = ResponseRouter()
    app.state.a2a_client = A2AClient()
    app.state.http_client = httpx.AsyncClient()
    yield
    await app.state.http_client.aclose()


app = FastAPI(title="Channel Gateway", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/message")
async def receive_message(req: GatewayRequest) -> GatewayResponse:
    """Receive a message from any channel and forward to the command agent."""
    identity: IdentityResolver = app.state.identity
    router: ResponseRouter = app.state.router
    a2a_client: A2AClient = app.state.a2a_client
    http_client: httpx.AsyncClient = app.state.http_client

    # Resolve identity
    customer_id = identity.resolve(req.channel, req.channel_user_id)
    if not customer_id:
        raise HTTPException(
            status_code=403,
            detail=f"Unknown user: channel={req.channel}, user={req.channel_user_id}",
        )

    # Session resolution: explicit task_id -> thread_id -> new session
    resolved_task_id = router.resolve_session(
        customer_id=customer_id,
        channel=req.channel,
        thread_id=req.thread_id,
        explicit_task_id=req.task_id,
    )
    a2a_task_id = resolved_task_id  # None for new conversations

    if resolved_task_id:
        router.update_channel(
            task_id=resolved_task_id,
            channel=req.channel,
            channel_user_id=req.channel_user_id,
            channel_message_id=req.message_id,
            thread_id=req.thread_id,
            metadata=req.metadata,
        )
        logger.info(
            "Follow-up from %s on %s, task %s",
            customer_id, req.channel, resolved_task_id,
        )

    # Forward to command agent via A2A
    if req.input_mode == "form" and req.workflow_type and req.form_data:
        result = await a2a_client.send_form(
            customer_id=customer_id,
            workflow_type=req.workflow_type,
            form_data=req.form_data,
            http_client=http_client,
            task_id=a2a_task_id,
        )
    else:
        result = await a2a_client.send_message(
            customer_id=customer_id,
            text=req.text,
            http_client=http_client,
            task_id=a2a_task_id,
        )

    response_text = result.get("response", "")
    approval_form = result.get("approval_form")
    task_id = result.get("task_id", resolved_task_id or str(uuid.uuid4()))

    # Register new task if this was a new conversation
    if not resolved_task_id:
        router.register(
            task_id=task_id,
            customer_id=customer_id,
            channel=req.channel,
            channel_user_id=req.channel_user_id,
            channel_message_id=req.message_id,
            thread_id=req.thread_id,
            metadata=req.metadata,
        )
        logger.info(
            "New task %s from %s on %s",
            task_id, customer_id, req.channel,
        )

    # Clear task if A2A reports canceled state (keep completed/active tasks for multi-turn)
    task_state = result.get("task_state", "")
    if task_state == "canceled":
        router.clear_task(task_id, customer_id)

    return GatewayResponse(
        response=response_text,
        status=result.get("status", "completed"),
        channel=req.channel,
        customer_id=customer_id,
        task_id=task_id,
        approval_form=approval_form,
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
