"""Base interface for channel adapters."""

from abc import ABC, abstractmethod

from pydantic import BaseModel


class InboundMessage(BaseModel):
    """Normalized message envelope produced by all channel adapters."""

    customer_id: str = ""  # populated by identity resolver, not adapter
    text: str
    channel: str
    channel_user_id: str
    channel_message_id: str = ""
    thread_id: str = ""  # channel-native thread identifier (Slack thread_ts, email In-Reply-To)
    metadata: dict = {}


class ChannelAdapter(ABC):
    """Interface for channel-specific message ingestion."""

    @property
    @abstractmethod
    def channel_name(self) -> str:
        """Return the channel identifier (e.g. 'web', 'slack', 'email')."""

    @abstractmethod
    def parse_message(self, raw: dict) -> InboundMessage:
        """Parse a channel-native payload into a normalized InboundMessage."""
