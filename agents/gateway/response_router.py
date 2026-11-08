"""Response routing: map task_id back to originating channel for delivery.

Supports multiple concurrent sessions per customer, with thread-based
session resolution and TTL-based expiry.
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

SESSION_TTL_SECONDS = 1800  # 30 minutes


@dataclass
class RouteEntry:
    channel: str
    channel_user_id: str
    channel_message_id: str
    customer_id: str
    thread_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)


class ResponseRouter:
    """Tracks which channel originated each task for response delivery.

    Supports multiple concurrent sessions per customer. Sessions are
    resolved by explicit task_id, channel thread_id, or default to new.
    """

    def __init__(self) -> None:
        self._routes: dict[str, RouteEntry] = {}
        # 1:many — customer can have multiple active sessions
        self._customer_sessions: dict[str, list[str]] = {}
        # Channel thread -> session mapping
        self._thread_sessions: dict[tuple[str, str], str] = {}

    def register(
        self,
        task_id: str,
        customer_id: str,
        channel: str,
        channel_user_id: str,
        channel_message_id: str = "",
        thread_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record the originating channel for a task."""
        now = time.monotonic()
        self._routes[task_id] = RouteEntry(
            channel=channel,
            channel_user_id=channel_user_id,
            channel_message_id=channel_message_id,
            customer_id=customer_id,
            thread_id=thread_id,
            metadata=metadata or {},
            created_at=now,
            last_activity=now,
        )
        self._customer_sessions.setdefault(customer_id, []).append(task_id)
        if thread_id:
            self._thread_sessions[(channel, thread_id)] = task_id

    def resolve_session(
        self,
        customer_id: str,
        channel: str,
        thread_id: str = "",
        explicit_task_id: str | None = None,
    ) -> str | None:
        """Find an existing session for this message, or None for new session.

        Resolution order:
        1. Explicit task_id (from UI or form submission)
        2. Channel thread_id lookup
        3. None -> caller creates new session
        """
        # Lazily sweep expired sessions
        self._sweep_expired()

        # 1. Explicit task_id
        if explicit_task_id and explicit_task_id in self._routes:
            entry = self._routes[explicit_task_id]
            if entry.customer_id == customer_id:
                return explicit_task_id
            logger.warning(
                "Task %s belongs to %s, not %s",
                explicit_task_id, entry.customer_id, customer_id,
            )
            return None

        # 2. Thread-based resolution
        if thread_id:
            task_id = self._thread_sessions.get((channel, thread_id))
            if task_id and task_id in self._routes:
                return task_id
            if task_id:
                # Thread maps to an expired/cleared session
                logger.warning(
                    "Thread %s on %s mapped to expired session %s",
                    thread_id, channel, task_id,
                )
                del self._thread_sessions[(channel, thread_id)]

        # 3. No match — new session
        return None

    def update_channel(
        self,
        task_id: str,
        channel: str,
        channel_user_id: str,
        channel_message_id: str = "",
        thread_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Update the reply channel and refresh activity timestamp."""
        entry = self._routes.get(task_id)
        if entry:
            entry.channel = channel
            entry.channel_user_id = channel_user_id
            entry.channel_message_id = channel_message_id
            entry.last_activity = time.monotonic()
            if metadata:
                entry.metadata = metadata
            if thread_id and not entry.thread_id:
                entry.thread_id = thread_id
                self._thread_sessions[(channel, thread_id)] = task_id

    def get_route(self, task_id: str) -> RouteEntry | None:
        return self._routes.get(task_id)

    def get_active_sessions(self, customer_id: str) -> list[str]:
        """Return all active task_ids for a customer."""
        self._sweep_expired()
        return list(self._customer_sessions.get(customer_id, []))

    def clear_task(self, task_id: str, customer_id: str) -> None:
        """Remove a completed task from routing tables."""
        entry = self._routes.pop(task_id, None)
        if entry and entry.thread_id:
            self._thread_sessions.pop((entry.channel, entry.thread_id), None)
        sessions = self._customer_sessions.get(customer_id, [])
        if task_id in sessions:
            sessions.remove(task_id)
            if not sessions:
                del self._customer_sessions[customer_id]

    def _sweep_expired(self) -> None:
        """Remove sessions that have exceeded the TTL."""
        now = time.monotonic()
        expired = [
            tid for tid, entry in self._routes.items()
            if now - entry.last_activity > SESSION_TTL_SECONDS
        ]
        for tid in expired:
            entry = self._routes.pop(tid)
            logger.info("Session %s expired (idle %.0fs)", tid, now - entry.last_activity)
            if entry.thread_id:
                self._thread_sessions.pop((entry.channel, entry.thread_id), None)
            sessions = self._customer_sessions.get(entry.customer_id, [])
            if tid in sessions:
                sessions.remove(tid)
                if not sessions:
                    self._customer_sessions.pop(entry.customer_id, None)
