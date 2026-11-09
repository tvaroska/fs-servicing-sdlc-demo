"""Deploy-time catalog registration and seeded approval records for internal & vendor agents."""

from __future__ import annotations

import argparse
import asyncio
import os
from typing import Any

import httpx

from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.servicing import agent_card_to_dict, extract_servicing_extension
from bank.control_plane.catalog import register_internal_agent, seed_catalog_approval
from bank.control_plane.store import ControlPlaneStore
from specialists.address_change.server import AGENT_CARD as ADDR_CARD
from specialists.close_account.server import AGENT_CARD as CLOSE_CARD
from specialists.mail_hold.server import AGENT_CARD as HOLD_CARD
from specialists.open_account.server import AGENT_CARD as OPEN_CARD

DOCKER_URLS: dict[str, str] = {
    "address_change": "http://address-change:8201",
    "mail_hold": "http://mail-hold:8202",
    "open_account": "http://open-account:8203",
    "close_account": "http://close-account:8204",
}

INTERNAL_CARDS = (ADDR_CARD, HOLD_CARD, OPEN_CARD, CLOSE_CARD)


def _rewrite_card_url(card_dict: dict[str, Any], target_url: str) -> None:
    card_dict["url"] = target_url
    for key in ("supportedInterfaces", "supported_interfaces"):
        ifaces = card_dict.get(key)
        if isinstance(ifaces, list):
            for iface in ifaces:
                if isinstance(iface, dict):
                    iface["url"] = target_url


def build_specialist_card_dicts(*, docker_urls: bool = False) -> list[dict[str, Any]]:
    """Return serialized AgentCard dicts for all internal specialists."""
    cards: list[dict[str, Any]] = []
    for card in INTERNAL_CARDS:
        card_dict = agent_card_to_dict(card)
        if docker_urls and card.name in DOCKER_URLS:
            _rewrite_card_url(card_dict, DOCKER_URLS[card.name])
        cards.append(card_dict)
    return cards


async def seed_all_internal_agents(
    store: ControlPlaneStore,
    *,
    docker_urls: bool = False,
    image_digest: str = "sha256:pass_b_v1",
    reviewer_id: str = "dana",
    second_approver_id: str = "coo",
    request_id: str = "req_seed_catalog",
) -> list[dict[str, Any]]:
    """Seed baseline approval records (reviewer Dana, second approver COO, card SHA, digest)."""
    results: list[dict[str, Any]] = []
    for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
        row = await seed_catalog_approval(
            store,
            card=card_dict,
            image_digest=f"{image_digest}:{card_dict['name']}",
            reviewer_id=reviewer_id,
            second_approver_id=second_approver_id,
            request_id=request_id,
        )
        results.append(row)
    return results


async def register_all_internal_agents(
    store: ControlPlaneStore,
    *,
    docker_urls: bool = False,
    image_digest: str = "sha256:pass_b_v1",
    seed_approvals: bool = False,
) -> list[dict[str, Any]]:
    """Register all internal specialists against a ControlPlaneStore (no auto-approve)."""
    if seed_approvals:
        await seed_all_internal_agents(
            store,
            docker_urls=docker_urls,
            image_digest=image_digest,
        )
    results: list[dict[str, Any]] = []
    for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
        row = await register_internal_agent(
            store,
            card=card_dict,
            image_digest=f"{image_digest}:{card_dict['name']}",
        )
        results.append(row)
    return results


async def register_vendor_via_http(
    control_plane_url: str,
    vendor_url: str,
    *,
    seed_approvals: bool = False,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fetch signed vendor card from `vendor_url` and upload/approve in Control Plane."""
    own_client = client is None
    http = client or httpx.AsyncClient(base_url=control_plane_url, timeout=15.0)
    dana_tok = issue_identity_token("dana", "risk")
    coo_tok = issue_identity_token("coo", "coo")
    try:
        async with httpx.AsyncClient(timeout=10.0) as vclient:
            card_resp = await vclient.get(
                f"{vendor_url.rstrip('/')}/.well-known/agent-card.json"
            )
            card_resp.raise_for_status()
            signed_card = card_resp.json()

        up_resp = await http.post(
            "/catalog/vendor-cards",
            headers={HEADER_IDENTITY: dana_tok},
            json={"card": signed_card, "request_id": "req_seed_vendor"},
        )
        up_resp.raise_for_status()
        row = up_resp.json()
        name = str(row["name"])

        if seed_approvals and row.get("status") != "approved":
            ext = extract_servicing_extension(signed_card)
            default_scopes = {
                skill: list(spec.data_scope) for skill, spec in ext.skills.items()
            }
            rev_resp = await http.post(
                f"/catalog/{name}/review",
                headers={HEADER_IDENTITY: dana_tok},
                json={
                    "decision": "approve",
                    "data_scopes": default_scopes,
                    "request_id": "req_seed_vendor",
                },
            )
            rev_resp.raise_for_status()
            sec_resp = await http.post(
                f"/catalog/{name}/second-approval",
                headers={HEADER_IDENTITY: coo_tok},
                json={
                    "decision": "approve",
                    "request_id": "req_seed_vendor",
                },
            )
            sec_resp.raise_for_status()
            row = sec_resp.json()
        return row
    finally:
        if own_client:
            await http.aclose()


async def register_all_via_http(
    control_plane_url: str,
    *,
    docker_urls: bool = False,
    image_digest: str = "sha256:pass_b_v1",
    seed_approvals: bool = False,
    vendor_url: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Register all internal specialists (and optional vendor) via HTTP."""
    own_client = client is None
    http = client or httpx.AsyncClient(base_url=control_plane_url, timeout=15.0)
    dana_tok = issue_identity_token("dana", "risk") if seed_approvals else ""
    coo_tok = issue_identity_token("coo", "coo") if seed_approvals else ""
    results: list[dict[str, Any]] = []
    try:
        for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
            name = str(card_dict["name"])
            resp = await http.post(
                "/catalog/register",
                json={
                    "card": card_dict,
                    "image_digest": f"{image_digest}:{name}",
                },
            )
            resp.raise_for_status()
            row = resp.json()

            if seed_approvals and row.get("status") != "approved":
                ext = extract_servicing_extension(card_dict)
                default_scopes = {
                    skill: list(spec.data_scope) for skill, spec in ext.skills.items()
                }
                rev_resp = await http.post(
                    f"/catalog/{name}/review",
                    headers={HEADER_IDENTITY: dana_tok},
                    json={
                        "decision": "approve",
                        "data_scopes": default_scopes,
                        "request_id": "req_seed_catalog",
                    },
                )
                rev_resp.raise_for_status()
                sec_resp = await http.post(
                    f"/catalog/{name}/second-approval",
                    headers={HEADER_IDENTITY: coo_tok},
                    json={
                        "decision": "approve",
                        "request_id": "req_seed_catalog",
                    },
                )
                sec_resp.raise_for_status()
                row = sec_resp.json()

            results.append(row)

        if vendor_url:
            vrow = await register_vendor_via_http(
                control_plane_url,
                vendor_url,
                seed_approvals=seed_approvals,
                client=http,
            )
            results.append(vrow)
    finally:
        if own_client:
            await http.aclose()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Register specialists in Control Plane")
    parser.add_argument(
        "--control-plane-url",
        default=os.getenv("FS_CONTROL_PLANE_URL", "http://localhost:8000"),
        help="Base URL of the Control Plane service",
    )
    parser.add_argument(
        "--seed-approvals",
        action="store_true",
        default=False,
        help="Seed baseline review (Dana) and second approval (COO) records into the audit trail",
    )
    parser.add_argument(
        "--docker",
        action="store_true",
        default=os.getenv("FS_DOCKER_URLS", "").lower() in {"1", "true", "yes"},
        help="Use Docker Compose service hostnames for specialist URLs",
    )
    parser.add_argument(
        "--vendor-url",
        default=None,
        help="Optional Card Services vendor URL to upload signed AgentCard from",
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
            docker_urls=args.docker,
            image_digest=args.image_digest,
            seed_approvals=args.seed_approvals,
            vendor_url=args.vendor_url,
        )
    )
    names = ", ".join(f"{r['name']} ({r['status']})" for r in rows)
    print(f"Registered {len(rows)} catalog agents: {names}")


if __name__ == "__main__":
    main()
