#!/usr/bin/env python3
"""Export deterministic OpenAPI and A2A v1.0 wire contract snapshots under `specs/`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from a2a.types import AgentSkill

from bank.channel.server import create_channel_app
from bank.common.keys import REPO_ROOT
from bank.common.servicing import (
    SkillExtensionSpec,
    agent_card_to_dict,
    build_servicing_agent_card,
)
from bank.control_plane.server import create_control_plane_app
from bank.core.server import create_core_app
from bank.egress.server import create_egress_app
from bank.orchestrator.server import AGENT_CARD as ORCH_CARD
from bank.records.server import create_records_app
from specialists.address_change.server import AGENT_CARD as ADDR_CARD
from specialists.close_account.server import AGENT_CARD as CLOSE_CARD
from specialists.mail_hold.server import AGENT_CARD as HOLD_CARD
from specialists.open_account.server import AGENT_CARD as OPEN_CARD

SPECS_DIR = REPO_ROOT / "specs"


def build_unsigned_vendor_card_snapshot(version: str) -> dict[str, Any]:
    """Build the canonical unsigned A2A v1.0 `card_services` AgentCard for v1 or v2."""
    is_v2 = version in {"2", "2.0.0"}
    semver = "2.0.0" if is_v2 else "1.0.0"
    skills = [
        AgentSkill(
            id="freeze_card",
            name="Freeze Card",
            description="Freeze an active debit or credit card immediately.",
            tags=["card", "security"],
        )
    ]
    skill_specs: dict[str, SkillExtensionSpec] = {
        "freeze_card": SkillExtensionSpec(
            input_schema={
                "type": "object",
                "properties": {
                    "card_token": {
                        "type": "string",
                        "x-customer-handle": "card",
                        "description": "Card on file to freeze",
                    }
                },
                "required": ["card_token"],
            },
            data_scope=["card_token"],
            modes=["prepare", "execute"],
        )
    }
    if is_v2:
        skills.append(
            AgentSkill(
                id="replace_card",
                name="Replace Card",
                description="Freeze card and ship a replacement to the customer mailing address.",
                tags=["card", "replacement"],
            )
        )
        skill_specs["replace_card"] = SkillExtensionSpec(
            input_schema={
                "type": "object",
                "properties": {
                    "card_token": {
                        "type": "string",
                        "x-customer-handle": "card",
                        "description": "Card on file to replace",
                    },
                    "mailing_address": {
                        "type": "string",
                        "description": "Customer mailing address for card delivery",
                    },
                },
                "required": ["card_token", "mailing_address"],
            },
            data_scope=["card_token", "mailing_address"],
            modes=["prepare", "execute"],
        )
    card = build_servicing_agent_card(
        name="card_services",
        description="External card processor",
        url="http://localhost:8401",
        version=semver,
        display_name="Card Services Vendor",
        owner="External Card Processor Inc.",
        risk_tier="low",
        skills=skills,
        skill_specs=skill_specs,
    )
    return agent_card_to_dict(card)


def collect_openapi_specs() -> dict[str, dict[str, Any]]:
    """Build live FastAPI OpenAPI 3.x schemas for every HTTP bank service."""
    return {
        "control_plane": create_control_plane_app().openapi(),
        "records": create_records_app(control_plane_url="http://control-plane").openapi(),
        "core": create_core_app().openapi(),
        "egress": create_egress_app().openapi(),
        "channel": create_channel_app().openapi(),
    }


def collect_a2a_card_specs() -> dict[str, dict[str, Any]]:
    """Build canonical A2A v1.0 AgentCard JSON snapshots for internal and vendor agents."""
    return {
        "orchestrator": agent_card_to_dict(ORCH_CARD),
        "address_change": agent_card_to_dict(ADDR_CARD),
        "mail_hold": agent_card_to_dict(HOLD_CARD),
        "open_account": agent_card_to_dict(OPEN_CARD),
        "close_account": agent_card_to_dict(CLOSE_CARD),
        "card_services_v1": build_unsigned_vendor_card_snapshot("1"),
        "card_services_v2": build_unsigned_vendor_card_snapshot("2"),
    }


def write_specs(specs_dir: Path | None = None) -> list[Path]:
    """Write formatted JSON snapshots under `specs/openapi/` and `specs/a2a/`."""
    base = specs_dir or SPECS_DIR
    written: list[Path] = []
    for subdir, specs in (
        ("openapi", collect_openapi_specs()),
        ("a2a", collect_a2a_card_specs()),
    ):
        target_dir = base / subdir
        target_dir.mkdir(parents=True, exist_ok=True)
        for name, payload in sorted(specs.items()):
            path = target_dir / f"{name}.json"
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            written.append(path)
    return written


def main() -> int:
    paths = write_specs()
    for p in paths:
        print(p.relative_to(REPO_ROOT).as_posix())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
