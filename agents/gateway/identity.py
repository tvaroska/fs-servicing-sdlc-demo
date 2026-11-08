"""Identity resolution: map (channel, channel_user_id) to customer_id."""

import logging
from pathlib import Path

import yaml

from agents.common.config import CONFIG_DIR

logger = logging.getLogger(__name__)


class IdentityResolver:
    """Resolves channel-specific user identifiers to canonical customer_id.

    Uses a static YAML mapping loaded from config/identity.yaml.
    """

    def __init__(self, config_path: Path | None = None) -> None:
        self._map: dict[tuple[str, str], str] = {}
        path = config_path or (CONFIG_DIR / "identity.yaml")
        self._load(path)

    def _load(self, path: Path) -> None:
        with open(path) as f:
            data = yaml.safe_load(f)
        for entry in data.get("identities", []):
            customer_id = entry["customer_id"]
            for channel, channel_user_id in entry.get("channels", {}).items():
                self._map[(channel, channel_user_id)] = customer_id
        logger.info("Loaded %d identity mappings", len(self._map))

    def resolve(self, channel: str, channel_user_id: str) -> str | None:
        """Return customer_id for the given channel + user, or None."""
        return self._map.get((channel, channel_user_id))
