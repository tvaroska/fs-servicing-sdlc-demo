"""Mail Hold specialist (`:8202`) — plain Python handler on `ServicingAgentExecutor`."""

from specialists.mail_hold.server import AGENT_CARD, create_mail_hold_app
from specialists.mail_hold.service import handle_mail_hold

__all__ = ["AGENT_CARD", "create_mail_hold_app", "handle_mail_hold"]
