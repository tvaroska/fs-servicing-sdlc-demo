"""Deploy-time catalog registration and seeded approvals (`ADR-012`)."""

from __future__ import annotations

import argparse
import asyncio
import os
from typing import Any

import httpx

from bank.common.clients import ControlPlaneClient
from bank.common.servicing import agent_card_to_dict, extract_servicing_extension
from bank.control_plane.catalog import register_internal_agent, seed_catalog_approval
from bank.control_plane.store import ControlPlaneStore
from specialists.address_change.server import AGENT_CARD as ADDR_CARD
from specialists.close_account.server import AGENT_CARD as CLOSE_CARD
from specialists.mail_hold.server import AGENT_CARD as HOLD_CARD
from specialists.open_account.server import AGENT_CARD as OPEN_CARD

DEMO_STAFF_PASSWORD = "password123"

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
    """Register all internal specialists against a ControlPlaneStore."""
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


async def _approve_agents_via_staff_bff(
    entries: list[dict[str, Any]],
    *,
    bff_url: str,
    bff_client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Sign in through the UI BFF as `dana` (risk) and `coo` (second approver) and approve cards."""
    own_client = bff_client is None
    http = bff_client or httpx.AsyncClient(base_url=bff_url, timeout=15.0)
    base_prefix = "" if bff_client is not None else bff_url.rstrip("/")

    try:
        # 1. Sign in as Dana (Risk Lead) and review each pending agent card
        dana_login = await http.post(
            f"{base_prefix}/api/session",
            json={"username": "dana", "password": DEMO_STAFF_PASSWORD},
        )
        dana_login.raise_for_status()
        dana_cookie_val = dana_login.cookies.get("fs_identity", "")
        dana_headers = {"Cookie": f"fs_identity={dana_cookie_val}"} if dana_cookie_val else {}

        for entry in entries:
            if entry.get("status") == "approved":
                continue
            name = str(entry["name"])
            ext = extract_servicing_extension(entry["card"])
            default_scopes = {
                skill: list(spec.data_scope) for skill, spec in ext.skills.items()
            }
            rev_resp = await http.post(
                f"{base_prefix}/api/staff/catalog/{name}/review",
                headers=dana_headers,
                json={
                    "decision": "approve",
                    "data_scopes": default_scopes,
                    "request_id": "req_seed_review",
                },
            )
            rev_resp.raise_for_status()

        # 2. Sign in as COO (second approver) and grant second approval
        coo_login = await http.post(
            f"{base_prefix}/api/session",
            json={"username": "coo", "password": DEMO_STAFF_PASSWORD},
        )
        coo_login.raise_for_status()
        coo_cookie_val = coo_login.cookies.get("fs_identity", "")
        coo_headers = {"Cookie": f"fs_identity={coo_cookie_val}"} if coo_cookie_val else {}

        approved_rows: list[dict[str, Any]] = []
        for entry in entries:
            if entry.get("status") == "approved":
                approved_rows.append(entry)
                continue
            name = str(entry["name"])
            sec_resp = await http.post(
                f"{base_prefix}/api/staff/catalog/{name}/second-approval",
                headers=coo_headers,
                json={
                    "decision": "approve",
                    "request_id": "req_seed_second_approval",
                },
            )
            sec_resp.raise_for_status()
            approved_rows.append(sec_resp.json())
        return approved_rows
    finally:
        if own_client:
            await http.aclose()


async def register_vendor_via_http(
    control_plane_url: str,
    vendor_url: str,
    *,
    seed_approvals: bool = False,
    ui_url: str | None = None,
    client: httpx.AsyncClient | None = None,
    vendor_client: httpx.AsyncClient | None = None,
    ui_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fetch signed vendor card from `vendor_url` and register with `registrar` key."""
    cp_client = ControlPlaneClient(
        http_client=client,
        base_url=control_plane_url,
        caller_service="registrar",
    )
    own_vclient = vendor_client is None
    vhttp = vendor_client or httpx.AsyncClient(timeout=10.0)
    try:
        card_url = (
            "/.well-known/agent-card.json"
            if vendor_client is not None
            else f"{vendor_url.rstrip('/')}/.well-known/agent-card.json"
        )
        card_resp = await vhttp.get(card_url)
        card_resp.raise_for_status()
        signed_card = card_resp.json()

        entry = await cp_client.upload_vendor_card(
            card=signed_card,
            request_id="req_seed_vendor",
            caller_service="registrar",
        )
        row = entry.model_dump(mode="json")
        if seed_approvals and row.get("status") != "approved":
            effective_bff = ui_url or os.getenv("FS_UI_URL") or control_plane_url
            has_ui_url = bool(ui_url or os.getenv("FS_UI_URL"))
            effective_client = ui_client or (client if not has_ui_url else None)
            approved = await _approve_agents_via_staff_bff(
                [row],
                bff_url=effective_bff,
                bff_client=effective_client,
            )
            row = approved[0]
        return row
    finally:
        if own_vclient:
            await vhttp.aclose()
        await cp_client.aclose()


async def register_all_via_http(
    control_plane_url: str,
    *,
    docker_urls: bool = False,
    image_digest: str = "sha256:pass_b_v1",
    seed_approvals: bool = False,
    vendor_url: str | None = None,
    ui_url: str | None = None,
    client: httpx.AsyncClient | None = None,
    vendor_client: httpx.AsyncClient | None = None,
    ui_client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Register all internal specialists (and optional vendor) via HTTP using `registrar` key."""
    cp_client = ControlPlaneClient(
        http_client=client,
        base_url=control_plane_url,
        caller_service="registrar",
    )
    results: list[dict[str, Any]] = []
    try:
        for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
            name = str(card_dict["name"])
            entry = await cp_client.register_internal_card(
                card=card_dict,
                image_digest=f"{image_digest}:{name}",
                request_id="req_seed_catalog",
                caller_service="registrar",
            )
            results.append(entry.model_dump(mode="json"))

        if vendor_url:
            vrow = await register_vendor_via_http(
                control_plane_url,
                vendor_url,
                seed_approvals=False,
                ui_url=ui_url,
                client=client,
                vendor_client=vendor_client,
                ui_client=ui_client,
            )
            results.append(vrow)

        if seed_approvals:
            effective_bff = ui_url or os.getenv("FS_UI_URL") or control_plane_url
            has_ui_url = bool(ui_url or os.getenv("FS_UI_URL"))
            effective_client = ui_client or (client if not has_ui_url else None)
            results = await _approve_agents_via_staff_bff(
                results,
                bff_url=effective_bff,
                bff_client=effective_client,
            )
    finally:
        await cp_client.aclose()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Register specialists in Control Plane")
    parser.add_argument(
        "--control-plane-url",
        default=os.getenv("FS_CONTROL_PLANE_URL", "http://localhost:8000"),
        help="Base URL of the Control Plane service",
    )
    parser.add_argument(
        "--ui-url",
        default=os.getenv("FS_UI_URL"),
        help="Base URL of the UI BFF service for Dana/COO four-eyes sign-in",
    )
    parser.add_argument(
        "--seed-approvals",
        action="store_true",
        default=False,
        help="Sign in through UI BFF as Dana and COO and approve registered catalog entries",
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
            ui_url=args.ui_url,
        )
    )
    names = ", ".join(f"{r['name']} ({r['status']})" for r in rows)
    print(f"Registered {len(rows)} catalog agents: {names}")


if __name__ == "__main__":
    main()
