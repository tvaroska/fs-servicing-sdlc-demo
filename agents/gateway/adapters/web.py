"""Web (HTTP/JSON) channel adapter."""

import uuid

from .base import ChannelAdapter, InboundMessage


class WebAdapter(ChannelAdapter):
    """Handles messages from the web UI channel."""

    @property
    def channel_name(self) -> str:
        return "web"

    def parse_message(self, raw: dict) -> InboundMessage:
        return InboundMessage(
            text=raw.get("text", ""),
            channel="web",
            channel_user_id=raw.get("channel_user_id", raw.get("session_id", "")),
            channel_message_id=raw.get("message_id", str(uuid.uuid4())),
            thread_id=raw.get("thread_id", ""),
            metadata=raw.get("metadata", {}),
        )
