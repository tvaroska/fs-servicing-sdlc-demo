"""Egress allowlist and per-skill data-scope enforcement (`config/egress.yaml`, Pass E1)."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from bank.common.keys import REPO_ROOT, hash_key_material, load_egress_keys

DEFAULT_EGRESS_CONFIG_PATH = REPO_ROOT / "config" / "egress.yaml"


class EgressViolationError(PermissionError):
    """Raised when an outbound request violates allowlists, scopes, ownership, or suspension."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 403,
        source_agent: str = "unknown",
        destination: str = "unknown",
        over_shared_fields: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.source_agent = source_agent
        self.destination = destination
        self.over_shared_fields = over_shared_fields or []


class EgressRuleEngine:
    """Evaluates source-key allowlists (`config/egress.yaml`) and per-skill data scopes."""

    def __init__(
        self,
        config_path: Path | None = None,
        *,
        secrets_dir: Path | None = None,
    ) -> None:
        self._path = config_path or DEFAULT_EGRESS_CONFIG_PATH
        self._secrets_dir = secrets_dir
        raw = yaml.safe_load(self._path.read_text(encoding="utf-8")) or {}
        sources = raw.get("sources") or {}
        self._allowed_destinations: dict[str, set[str]] = {}
        self._allowed_routes: dict[str, set[str]] = {}
        for src_name, cfg in sources.items():
            if isinstance(cfg, Mapping):
                dests = cfg.get("allowed_destinations") or []
                self._allowed_destinations[str(src_name)] = {str(d) for d in dests}
                routes = cfg.get("allowed_routes") or []
                if routes:
                    self._allowed_routes[str(src_name)] = {str(r) for r in routes}

    def resolve_source_agent(
        self,
        egress_key: str | None,
        *,
        revoked_key_hashes: set[str],
    ) -> str:
        """Resolve an `x-fs-egress-key` header to its source agent name or raise."""
        if not egress_key or not egress_key.strip():
            raise EgressViolationError(
                "missing_egress_key",
                "Missing x-fs-egress-key header",
            )
        token = egress_key.strip()
        if hash_key_material(token) in revoked_key_hashes:
            raise EgressViolationError(
                "revoked_egress_key",
                "Egress key has been revoked",
            )
        known = load_egress_keys(self._secrets_dir)
        for agent_name, expected in known.items():
            if secrets.compare_digest(token, expected):
                return agent_name
        raise EgressViolationError(
            "invalid_egress_key",
            "Unrecognized x-fs-egress-key header",
        )

    def check_destination_allowed(
        self,
        source_agent: str,
        destination: str,
        *,
        route: str | None = None,
    ) -> None:
        """Verify that `source_agent` may call `destination` (and specific `route` if given)."""
        allowed = self._allowed_destinations.get(source_agent, set())
        if destination not in allowed:
            raise EgressViolationError(
                "destination_not_allowed",
                f"Source agent {source_agent!r} is not allowed to call {destination!r}",
                source_agent=source_agent,
                destination=destination,
            )
        if route is not None and source_agent in self._allowed_routes:
            qualified = f"{destination}:{route}"
            if qualified not in self._allowed_routes[source_agent]:
                raise EgressViolationError(
                    "route_not_allowed",
                    f"Source agent {source_agent!r} is not allowed on route {qualified!r}",
                    source_agent=source_agent,
                    destination=destination,
                )

    @staticmethod
    def check_skill_data_scope(
        *,
        source_agent: str,
        destination: str,
        skill: str,
        values: Mapping[str, Any],
        approved_scopes: Mapping[str, list[str]],
    ) -> list[str]:
        """Verify all keys in `values` fit inside `approved_scopes[skill]` and return names."""
        if skill in approved_scopes:
            allowed_fields = set(approved_scopes[skill])
        elif "*" in approved_scopes or "all" in approved_scopes:
            allowed_fields = set(approved_scopes.get("*") or approved_scopes.get("all") or [])
        else:
            raise EgressViolationError(
                "skill_not_approved",
                f"Skill {skill!r} is not approved on {destination!r}",
                source_agent=source_agent,
                destination=destination,
            )

        sent_fields = sorted(str(k) for k in values)
        disallowed = sorted(f for f in sent_fields if f not in allowed_fields)
        if disallowed:
            raise EgressViolationError(
                "data_scope_exceeded",
                (
                    f"Fields {disallowed} exceed approved data scope "
                    f"{sorted(allowed_fields)} for skill {skill!r} on {destination!r}"
                ),
                source_agent=source_agent,
                destination=destination,
                over_shared_fields=disallowed,
            )
        return sent_fields
