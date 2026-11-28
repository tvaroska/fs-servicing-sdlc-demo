"""Deploy-time catalog registration and deployer-signed baseline application."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
from a2a.types import AgentCard

from bank.common.canonical import sha256_canonical
from bank.common.clients import ControlPlaneClient
from bank.common.keys import REPO_ROOT
from bank.common.servicing import (
    agent_card_to_dict,
    dict_to_agent_card,
    extract_servicing_extension,
)
from bank.control_plane.catalog import (
    register_internal_agent,
    sign_baseline_manifest,
    verify_and_apply_baseline,
)
from bank.control_plane.store import ControlPlaneStore

DOCKER_URLS: dict[str, str] = {
    "address_change": "http://address-change:8201",
    "mail_hold": "http://mail-hold:8202",
    "open_account": "http://open-account:8203",
    "close_account": "http://close-account:8204",
}


def _default_internal_cards() -> tuple[AgentCard, ...]:
    """Import internal specialist cards lazily so partial callers skip unused frameworks."""
    from specialists.address_change.server import AGENT_CARD as ADDR_CARD
    from specialists.close_account.server import AGENT_CARD as CLOSE_CARD
    from specialists.mail_hold.server import AGENT_CARD as HOLD_CARD
    from specialists.open_account.server import AGENT_CARD as OPEN_CARD

    return (ADDR_CARD, HOLD_CARD, OPEN_CARD, CLOSE_CARD)


def _rewrite_card_url(card_dict: dict[str, Any], target_url: str) -> None:
    if "url" in card_dict:
        card_dict["url"] = target_url
    for key in ("supportedInterfaces", "supported_interfaces"):
        ifaces = card_dict.get(key)
        if isinstance(ifaces, list):
            for iface in ifaces:
                if isinstance(iface, dict):
                    iface["url"] = target_url


def build_specialist_card_dicts(
    *,
    docker_urls: bool = False,
    cards: Sequence[AgentCard | Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return serialized AgentCard dicts for internal specialists."""
    source = cards if cards is not None else _default_internal_cards()
    out: list[dict[str, Any]] = []
    for card in source:
        card_model = dict_to_agent_card(card)
        card_dict = agent_card_to_dict(card_model)
        if docker_urls and card_model.name in DOCKER_URLS:
            _rewrite_card_url(card_dict, DOCKER_URLS[card_model.name])
            card_dict = agent_card_to_dict(dict_to_agent_card(card_dict))
        out.append(card_dict)
    return out


def _compute_specialist_source_digest(name: str) -> str | None:
    pkg_dir = REPO_ROOT / "specialists" / name
    if not pkg_dir.is_dir():
        return None
    py_files = sorted(p for p in pkg_dir.rglob("*.py") if "__pycache__" not in p.parts)
    if not py_files:
        return None
    hasher = hashlib.sha256()
    for path in py_files:
        rel = path.relative_to(pkg_dir).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(path.read_bytes())
        hasher.update(b"\x00")
    return f"sha256:{hasher.hexdigest()}"


def _resolve_agent_image_digest(image_digest: str, name: str, card_sha: str) -> str:
    per_agent = (os.getenv(f"FS_IMAGE_DIGEST_{name.upper()}") or "").strip()
    if per_agent:
        return per_agent
    clean = (image_digest or "").strip()
    if not clean or clean in {"sha256:default", "default", "sha256:pass_b_v1"}:
        src_digest = _compute_specialist_source_digest(name)
        if src_digest is not None:
            return src_digest
        return f"sha256:{sha256_canonical({'agent_image': name, 'card_sha': card_sha})}"
    if ":" in clean.removeprefix("sha256:"):
        return clean
    return f"{clean}:{name}"


def build_signed_baseline_manifest(
    *,
    docker_urls: bool = False,
    image_digest: str = "",
    internal_cards: Sequence[AgentCard | Mapping[str, Any]] | None = None,
    vendor_card: Mapping[str, Any] | None = None,
    deployer_private_key_pem: bytes | None = None,
) -> dict[str, Any]:
    """Build and sign the deployment baseline manifest with `deployer.ed25519`."""
    internal_entries: list[dict[str, Any]] = []
    for card_dict in build_specialist_card_dicts(docker_urls=docker_urls, cards=internal_cards):
        ext = extract_servicing_extension(card_dict)
        scopes = {skill: list(spec.data_scope) for skill, spec in ext.skills.items()}
        name = str(card_dict["name"])
        card_sha = sha256_canonical(card_dict)
        digest = _resolve_agent_image_digest(image_digest, name, card_sha)
        internal_entries.append(
            {
                "name": name,
                "card": card_dict,
                "card_sha": card_sha,
                "image_digest": digest,
                "approved_scopes": scopes,
            }
        )

    vendor_entries: list[dict[str, Any]] = []
    if vendor_card is not None:
        v_model = dict_to_agent_card(vendor_card)
        v_dict = agent_card_to_dict(v_model)
        v_ext = extract_servicing_extension(v_model)
        v_scopes = {skill: list(spec.data_scope) for skill, spec in v_ext.skills.items()}
        v_sha = sha256_canonical({k: v for k, v in v_dict.items() if k != "signatures"})
        vendor_entries.append(
            {
                "name": v_model.name,
                "card": v_dict,
                "card_sha": v_sha,
                "image_digest": f"vendor:{v_model.version}",
                "approved_scopes": v_scopes,
            }
        )

    manifest = {
        "version": 1,
        "internal_agents": internal_entries,
        "vendor_cards": vendor_entries,
    }
    return sign_baseline_manifest(
        manifest,
        deployer_private_key_pem=deployer_private_key_pem,
    )


async def apply_baseline_to_store(
    store: ControlPlaneStore,
    *,
    docker_urls: bool = False,
    image_digest: str = "",
    internal_cards: Sequence[AgentCard | Mapping[str, Any]] | None = None,
    vendor_card: Mapping[str, Any] | None = None,
    request_id: str = "req_deploy",
) -> list[dict[str, Any]]:
    """Sign and apply a deployer baseline manifest to an in-process `ControlPlaneStore`."""
    bundle = build_signed_baseline_manifest(
        docker_urls=docker_urls,
        image_digest=image_digest,
        internal_cards=internal_cards,
        vendor_card=vendor_card,
    )
    return await verify_and_apply_baseline(
        store,
        manifest=bundle["manifest"],
        signature=bundle["signature"],
        request_id=request_id,
    )


async def register_all_internal_agents(
    store: ControlPlaneStore,
    *,
    docker_urls: bool = False,
    image_digest: str = "",
    apply_baseline: bool = False,
) -> list[dict[str, Any]]:
    """Register internal specialists against `store` (or apply deployer baseline)."""
    if apply_baseline:
        return await apply_baseline_to_store(
            store,
            docker_urls=docker_urls,
            image_digest=image_digest,
        )
    results: list[dict[str, Any]] = []
    for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
        name = str(card_dict["name"])
        card_sha = sha256_canonical(card_dict)
        row = await register_internal_agent(
            store,
            card=card_dict,
            image_digest=_resolve_agent_image_digest(image_digest, name, card_sha),
        )
        results.append(row)
    return results


async def _fetch_vendor_card(
    vendor_url: str,
    vendor_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    own_client = vendor_client is None
    vhttp = vendor_client or httpx.AsyncClient(timeout=10.0)
    try:
        card_url = (
            "/.well-known/agent-card.json"
            if vendor_client is not None
            else f"{vendor_url.rstrip('/')}/.well-known/agent-card.json"
        )
        resp = await vhttp.get(card_url)
        resp.raise_for_status()
        data = resp.json()
        return dict(data) if isinstance(data, dict) else {}
    finally:
        if own_client:
            await vhttp.aclose()


async def register_all_via_http(
    control_plane_url: str,
    *,
    docker_urls: bool = False,
    image_digest: str = "",
    apply_baseline: bool = False,
    vendor_url: str | None = None,
    client: httpx.AsyncClient | None = None,
    vendor_client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Register internal specialists (or apply signed deployer baseline) via HTTP."""
    cp_client = ControlPlaneClient(
        http_client=client,
        base_url=control_plane_url,
        caller_service="registrar",
    )
    try:
        signed_vendor: dict[str, Any] | None = None
        if vendor_url is not None or vendor_client is not None:
            signed_vendor = await _fetch_vendor_card(
                vendor_url or "http://card-vendor:8401",
                vendor_client=vendor_client,
            )

        if apply_baseline:
            bundle = build_signed_baseline_manifest(
                docker_urls=docker_urls,
                image_digest=image_digest,
                vendor_card=signed_vendor,
            )
            models = await cp_client.apply_baseline(
                signed_bundle=bundle,
                request_id="req_deploy",
                caller_service="registrar",
            )
            return [m.model_dump(mode="json") for m in models]

        results: list[dict[str, Any]] = []
        for card_dict in build_specialist_card_dicts(docker_urls=docker_urls):
            name = str(card_dict["name"])
            card_sha = sha256_canonical(card_dict)
            entry = await cp_client.register_internal_card(
                card=card_dict,
                image_digest=_resolve_agent_image_digest(image_digest, name, card_sha),
                request_id="req_deploy",
                caller_service="registrar",
            )
            results.append(entry.model_dump(mode="json"))

        if signed_vendor is not None:
            v_entry = await cp_client.upload_vendor_card(
                card=signed_vendor,
                request_id="req_deploy",
                caller_service="registrar",
            )
            results.append(v_entry.model_dump(mode="json"))
        return results
    finally:
        await cp_client.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Register internal specialists or apply deployer-signed catalog baseline."
    )
    parser.add_argument(
        "--control-plane-url",
        default=os.getenv("FS_CONTROL_PLANE_URL", "http://localhost:8000"),
    )
    parser.add_argument(
        "--vendor-url",
        default=None,
        help="Optional card vendor base URL (`http://card-vendor:8401`) for baseline v1 card.",
    )
    parser.add_argument(
        "--docker",
        action="store_true",
        help="Rewrite specialist card URLs to internal Docker Compose service hostnames.",
    )
    parser.add_argument(
        "--apply-baseline",
        action="store_true",
        help="Sign and apply the deployment baseline manifest with `deployer.ed25519`.",
    )
    parser.add_argument(
        "--image-digest",
        default=os.getenv("FS_IMAGE_DIGEST", ""),
    )
    args = parser.parse_args(argv)

    rows = asyncio.run(
        register_all_via_http(
            args.control_plane_url,
            docker_urls=args.docker,
            image_digest=args.image_digest,
            apply_baseline=args.apply_baseline,
            vendor_url=args.vendor_url,
        )
    )
    summary = ", ".join(f"{r['name']} ({r['status']})" for r in rows)
    print(f"Registered {len(rows)} catalog agents: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
