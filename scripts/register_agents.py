"""Deploy-time catalog registration for internal specialists (Build Plan §3.2 & §7 C2)."""

from __future__ import annotations

import argparse
import asyncio
import os
from typing import Any

import httpx

from bank.common.servicing import agent_card_to_dict
from bank.control_plane.catalog import register_internal_agent
from bank.control_plane.store import ControlPlaneStore
from specialists.address_change.server import AGENT_CARD as ADDR_CARD
from specialists.close_account.server import AGENT_CARD as CLOSE_CARD
from specialists.mail_hold.server import AGENT_CARD as HOLD_CARD

DOCKER_URLS: dict[str, str] = {
    "address_change": "http://address-change:8201",
    "mail_hold": "http://mail-hold:8202",
    "close_account": "http://close-account:8204",
}

INTERNAL_CARDS = (ADDR_CARD, HOLD_CARD, CLOSE_CARD)


def build_specialist_card_dicts(*, docker_urls: bool = False) -> list[dict[str, Any]]:
    """Return serialized AgentCard dicts for all internal specialists."""
    cards: list[dict[str, Any]] = []
    for card in INTERNAL_CARDS:
        card_dict = agent_card_to_dict(card)
        if docker_urls and card.name in DOCKER_URLS:
            card_dict["url"] = DOCKER_URLS[card.name]
        cards.append(card_dict)
    return cards


async def register_all_internal_agents(
    store: ControlPlaneStore,
    *,
    auto_approve: bool = True,
    docker_urls: bool = False,
    image_digest: str = "sha256:pass_b_v1",
) -> list[dict[str, Any]]:
    """Register all internal specialists directly against a ControlPlaneStore."""
    results: list[dict[str, Any]] = []
    for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
        row = await register_internal_agent(
            store,
            card=card_dict,
            image_digest=f"{image_digest}:{card_dict['name']}",
            auto_approve=auto_approve,
        )
        results.append(row)
    return results


async def register_all_via_http(
    control_plane_url: str,
    *,
    auto_approve: bool = True,
    docker_urls: bool = False,
    image_digest: str = "sha256:pass_b_v1",
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Register all internal specialists over HTTP via `POST /catalog/register`."""
    own_client = client is None
    http = client or httpx.AsyncClient(base_url=control_plane_url, timeout=15.0)
    results: list[dict[str, Any]] = []
    try:
        for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
            resp = await http.post(
                "/catalog/register",
                json={
                    "card": card_dict,
                    "image_digest": f"{image_digest}:{card_dict['name']}",
                    "auto_approve": auto_approve,
                },
            )
            resp.raise_for_status()
            results.append(resp.json())
    finally:
        if own_client:
            await http.aclose()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Register internal specialists in Control Plane")
    parser.add_argument(
        "--control-plane-url",
        default=os.getenv("FS_CONTROL_PLANE_URL", "http://localhost:8000"),
        help="Base URL of the Control Plane service",
    )
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        default=True,
        help="Automatically approve internal specialists on deploy",
    )
    parser.add_argument(
        "--docker",
        action="store_true",
        default=os.getenv("FS_DOCKER_URLS", "").lower() in {"1", "true", "yes"},
        help="Use Docker Compose service hostnames for specialist URLs",
    )
    parser.add_argument(
        "--image-digest",
        default=os.getenv("FS_IMAGE_DIGEST", "sha256:pass_b_v1"),
        help="Container image digest recorded in the catalog",
    )
    args = parser.parse_args()
    rows = asyncio.run(
        register_all_via_http(
            args.control_plane_url,
            auto_approve=args.auto_approve,
            docker_urls=args.docker,
            image_digest=args.image_digest,
        )
    )
    names = ", ".join(f"{r['name']} ({r['status']})" for r in rows)
    print(f"Registered {len(rows)} internal specialists: {names}")


if __name__ == "__main__":
    main()
