"""Shared declarative policy configuration loader (`config/policy.yaml`).

Reads `plan_order`, `actions`, `otp`, and `policy_hash` without importing
`bank.control_plane` internals, keeping policy evaluation inside `bank.control_plane`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from bank.common.canonical import sha256_bytes
from bank.common.keys import REPO_ROOT

DEFAULT_POLICY_PATH = REPO_ROOT / "config" / "policy.yaml"


@dataclass(frozen=True)
class PolicyConfig:
    """Immutable declarative view of `config/policy.yaml`."""

    policy_hash: str
    raw_config: dict[str, Any]
    plan_order: tuple[str, ...]
    otp_config: dict[str, Any]
    actions: dict[str, dict[str, Any]]

    def has_action(self, action: str) -> bool:
        """Return True when `action` has an explicit rule in `policy.yaml`."""
        return action in self.actions

    def sort_plan_actions(self, actions: list[str]) -> list[str]:
        """Sort action names according to `policy.yaml` `plan_order`."""
        order_index = {name: idx for idx, name in enumerate(self.plan_order)}
        return sorted(actions, key=lambda name: order_index.get(name, 999))


def load_policy_config(policy_path: Path | None = None) -> PolicyConfig:
    """Load and hash `config/policy.yaml`."""
    path = policy_path or DEFAULT_POLICY_PATH
    raw_bytes = path.read_bytes()
    raw_config: dict[str, Any] = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    return PolicyConfig(
        policy_hash=sha256_bytes(raw_bytes),
        raw_config=raw_config,
        plan_order=tuple(str(item) for item in (raw_config.get("plan_order") or [])),
        otp_config=dict(raw_config.get("otp") or {}),
        actions=dict(raw_config.get("actions") or {}),
    )
