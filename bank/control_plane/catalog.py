"""Catalog lifecycle: deploy registration, vendor JWS check, policy check, dual sign-off."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from a2a.types import AgentCard

from bank.common.canonical import sha256_canonical
from bank.common.keys import (
    REPO_ROOT,
    get_all_keys_for_agent,
    hash_key_material,
    load_public_key_pem,
)
from bank.common.servicing import (
    ServicingExtensionParams,
    agent_card_to_dict,
    dict_to_agent_card,
    extract_servicing_extension,
    verify_agent_card_signature,
)
from bank.control_plane.store import ControlPlaneStore, utc_now_iso

DEFAULT_VENDORS_PATH = REPO_ROOT / "config" / "vendors.yaml"

PERSONAL_DATA_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "full_name",
        "address",
        "mailing_address",
        "street",
        "phone",
        "email",
        "account_number",
        "account_id",
    }
)


def _validate_skills_have_policy_entries(
    store: ControlPlaneStore,
    card_model: AgentCard,
    ext: ServicingExtensionParams,
) -> None:
    """Refuse any catalog agent whose skills are missing from `config/policy.yaml`."""
    declared_skills = {str(sk.id) for sk in (card_model.skills or [])} | set(ext.skills.keys())
    if not declared_skills:
        msg = f"Agent card {card_model.name!r} declares zero skills"
        raise ValueError(msg)
    unmapped = sorted(sk for sk in declared_skills if not store.policy.has_action(sk))
    if unmapped:
        msg = (
            f"Catalog refuses agent {card_model.name!r}: skill(s) {unmapped} "
            "have no policy entry in policy.yaml"
        )
        raise ValueError(msg)


def _detect_broad_personal_data(
    scopes_by_skill: Mapping[str, list[str]],
    all_skills: set[str],
) -> bool:
    """Return True if any personal-data field is granted to >1 skill or to `'all'` / all skills."""
    if "*" in scopes_by_skill or "all" in scopes_by_skill:
        wildcard_fields = set(scopes_by_skill.get("*", [])) | set(scopes_by_skill.get("all", []))
        if wildcard_fields.intersection(PERSONAL_DATA_FIELDS):
            return True

    field_skill_counts: dict[str, int] = {}
    for skill_name, fields in scopes_by_skill.items():
        if skill_name in {"*", "all"}:
            continue
        for f in set(fields):
            if f in PERSONAL_DATA_FIELDS:
                field_skill_counts[f] = field_skill_counts.get(f, 0) + 1

    for count in field_skill_counts.values():
        if count > 1 or (len(all_skills) > 1 and count == len(all_skills)):
            return True
    return False


def _load_vendor_public_key(vendor_name: str, vendors_path: Path | None = None) -> bytes:
    path = vendors_path or DEFAULT_VENDORS_PATH
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    vendors = raw.get("vendors") or {}
    entry = vendors.get(vendor_name)
    if not isinstance(entry, Mapping):
        msg = f"Vendor {vendor_name!r} is not configured in {path.name}"
        raise ValueError(msg)
    if entry.get("public_key_pem"):
        return str(entry["public_key_pem"]).encode("utf-8")
    pub_file = str(entry.get("public_key_file") or "")
    if pub_file:
        key_name = pub_file.removesuffix(".ed25519.pub")
        return load_public_key_pem(key_name)
    msg = f"Vendor {vendor_name!r} is missing public_key_pem / public_key_file in {path.name}"
    raise ValueError(msg)


async def register_internal_agent(
    store: ControlPlaneStore,
    *,
    card: AgentCard | Mapping[str, Any],
    image_digest: str,
    request_id: str = "req_deploy",
) -> dict[str, Any]:
    """Register or update an internal specialist card and digest (`POST /catalog/register`)."""
    card_model = dict_to_agent_card(card)
    ext = extract_servicing_extension(card_model)
    _validate_skills_have_policy_entries(store, card_model, ext)

    card_dict = agent_card_to_dict(card_model)
    card_sha = sha256_canonical(card_dict)
    default_scopes = {skill: list(spec.data_scope) for skill, spec in ext.skills.items()}

    existing = await store.backend.select_one("catalog", where={"name": card_model.name})
    if existing is not None:
        if existing.get("kind") == "vendor":
            msg = (
                f"Cannot overwrite vendor catalog entry {card_model.name!r} "
                "with unsigned internal registration"
            )
            raise ValueError(msg)
        unchanged = (
            existing.get("card_sha") == card_sha and existing.get("image_digest") == image_digest
        )
        new_status = str(existing["status"]) if unchanged else "pending"
        await store.backend.update_rows(
            "catalog",
            where={"name": card_model.name},
            values={
                "card": card_dict,
                "card_sha": card_sha,
                "image_digest": image_digest,
                "status": new_status,
                "approved_scopes": existing["approved_scopes"] if unchanged else default_scopes,
                "broad_personal_data": (
                    bool(existing.get("broad_personal_data", False)) if unchanged else False
                ),
                "reviewed_by": existing.get("reviewed_by") if unchanged else None,
                "second_approved_by": existing.get("second_approved_by") if unchanged else None,
                "send_back_reason": existing.get("send_back_reason") if unchanged else None,
                "updated_at": utc_now_iso(),
            },
        )
        row = await store.backend.select_one("catalog", where={"name": card_model.name})
    else:
        row = await store.backend.insert_row(
            "catalog",
            {
                "name": card_model.name,
                "kind": "internal",
                "status": "pending",
                "card": card_dict,
                "card_sha": card_sha,
                "image_digest": image_digest,
                "approved_scopes": default_scopes,
                "broad_personal_data": False,
                "reviewed_by": None,
                "second_approved_by": None,
                "send_back_reason": None,
                "updated_at": utc_now_iso(),
            },
        )

    await store.record_event(
        request_id=request_id,
        event_type="catalog_registered",
        data={
            "agent": card_model.name,
            "kind": "internal",
            "card_sha": card_sha,
            "image_digest": image_digest,
            "status": row["status"] if row else "pending",
        },
        versions={
            "card_sha": card_sha,
            "image_digest": image_digest,
        },
    )
    return dict(row or {})


async def seed_catalog_approval(
    store: ControlPlaneStore,
    *,
    card: AgentCard | Mapping[str, Any],
    image_digest: str,
    reviewer_id: str = "dana",
    second_approver_id: str = "coo",
    request_id: str = "req_seed_catalog",
) -> dict[str, Any]:
    """Seed an explicit approval record (reviewer Dana, second approver COO, card SHA, digest)."""
    if reviewer_id == second_approver_id:
        msg = "Second approver must be a different person from the reviewer"
        raise ValueError(msg)

    reg = await register_internal_agent(
        store,
        card=card,
        image_digest=image_digest,
        request_id=request_id,
    )
    if (
        reg.get("status") == "approved"
        and reg.get("reviewed_by") == reviewer_id
        and reg.get("second_approved_by") == second_approver_id
    ):
        return reg

    ext = extract_servicing_extension(reg["card"])
    default_scopes = {skill: list(spec.data_scope) for skill, spec in ext.skills.items()}
    from bank.common.identity import issue_identity_token

    dana_token: str | None = None
    coo_token: str | None = None
    try:
        dana_token = issue_identity_token(reviewer_id, "risk")
        coo_token = issue_identity_token(second_approver_id, "coo")
    except (RuntimeError, ValueError, OSError):
        dana_token = None
        coo_token = None

    await review_catalog_agent(
        store,
        name=str(reg["name"]),
        reviewer_id=reviewer_id,
        decision="approve",
        data_scopes=default_scopes,
        request_id=request_id,
        identity_token=dana_token,
    )
    return await second_approve_catalog_agent(
        store,
        name=str(reg["name"]),
        approver_id=second_approver_id,
        decision="approve",
        request_id=request_id,
        identity_token=coo_token,
    )


async def upload_vendor_card(
    store: ControlPlaneStore,
    *,
    card: Mapping[str, Any],
    staff_id: str,
    request_id: str = "req_catalog",
    identity_token: str | None = None,
) -> dict[str, Any]:
    """Verify a signed vendor AgentCard against `vendors.yaml` and `policy.yaml` (`pending`)."""
    card_model = dict_to_agent_card(card)
    ext = extract_servicing_extension(card_model)
    _validate_skills_have_policy_entries(store, card_model, ext)

    pub_pem = _load_vendor_public_key(card_model.name, store.vendors_path)
    if not verify_agent_card_signature(card_model, pub_pem):
        msg = f"Invalid Ed25519 JWS signature on vendor card {card_model.name!r}"
        raise ValueError(msg)

    card_dict = agent_card_to_dict(card_model)
    card_sha = sha256_canonical({k: v for k, v in card_dict.items() if k != "signatures"})
    default_scopes = {skill: list(spec.data_scope) for skill, spec in ext.skills.items()}

    existing = await store.backend.select_one("catalog", where={"name": card_model.name})
    values = {
        "name": card_model.name,
        "kind": "vendor",
        "status": "pending",
        "card": card_dict,
        "card_sha": card_sha,
        "image_digest": f"vendor:{card_model.version}",
        "approved_scopes": default_scopes,
        "broad_personal_data": False,
        "reviewed_by": None,
        "second_approved_by": None,
        "send_back_reason": None,
        "updated_at": utc_now_iso(),
    }
    if existing is not None:
        await store.backend.update_rows("catalog", where={"name": card_model.name}, values=values)
        row = await store.backend.select_one("catalog", where={"name": card_model.name})
    else:
        row = await store.backend.insert_row("catalog", values)

    await store.record_event(
        request_id=request_id,
        event_type="catalog_registered",
        actor_kind="staff",
        actor_id=staff_id,
        identity_token=identity_token,
        data={
            "agent": card_model.name,
            "kind": "vendor",
            "card_sha": card_sha,
            "version": card_model.version,
            "status": "pending",
        },
    )
    return dict(row or {})


async def review_catalog_agent(
    store: ControlPlaneStore,
    *,
    name: str,
    reviewer_id: str,
    decision: str,
    data_scopes: Mapping[str, list[str]],
    request_id: str = "req_catalog",
    identity_token: str | None = None,
) -> dict[str, Any]:
    """Record `risk` review (`Dana`) and compute the `broad_personal_data` warning flag."""
    existing = await store.backend.select_one("catalog", where={"name": name})
    if existing is None:
        msg = f"Agent {name!r} not found in catalog"
        raise KeyError(msg)

    card_model = dict_to_agent_card(existing["card"])
    ext = extract_servicing_extension(card_model)
    _validate_skills_have_policy_entries(store, card_model, ext)

    all_skills = set(ext.skills.keys())
    broad_flag = _detect_broad_personal_data(data_scopes, all_skills)

    normalized_scopes: dict[str, list[str]] = {}
    if "*" in data_scopes or "all" in data_scopes:
        shared = list(data_scopes.get("*") or data_scopes.get("all") or [])
        for sk in all_skills:
            normalized_scopes[sk] = list(shared)
    else:
        for sk in all_skills:
            normalized_scopes[sk] = list(data_scopes.get(sk, []))

    new_status = "reviewed" if decision == "approve" else "pending"
    await store.backend.update_rows(
        "catalog",
        where={"name": name},
        values={
            "status": new_status,
            "approved_scopes": normalized_scopes,
            "broad_personal_data": broad_flag,
            "reviewed_by": reviewer_id,
            "send_back_reason": None,
            "updated_at": utc_now_iso(),
        },
    )
    updated = await store.backend.select_one("catalog", where={"name": name})
    card_sha = str(existing.get("card_sha") or "")
    image_digest = str(existing.get("image_digest") or "")
    await store.record_event(
        request_id=request_id,
        event_type="catalog_reviewed",
        actor_kind="staff",
        actor_id=reviewer_id,
        identity_token=identity_token,
        data={
            "agent": name,
            "decision": decision,
            "reviewer": reviewer_id,
            "card_sha": card_sha,
            "image_digest": image_digest,
            "broad_personal_data": broad_flag,
            "approved_scopes": normalized_scopes,
        },
        versions={
            "card_sha": card_sha,
            "image_digest": image_digest,
        },
    )
    return dict(updated or {})


async def second_approve_catalog_agent(
    store: ControlPlaneStore,
    *,
    name: str,
    approver_id: str,
    decision: str,
    reason: str | None = None,
    request_id: str = "req_catalog",
    identity_token: str | None = None,
) -> dict[str, Any]:
    """Record `coo` second approval or send-back (`reviewer != approver_id`)."""
    existing = await store.backend.select_one("catalog", where={"name": name})
    if existing is None:
        msg = f"Agent {name!r} not found in catalog"
        raise KeyError(msg)
    if existing.get("status") != "reviewed":
        msg = f"Agent {name!r} must be in 'reviewed' state before second approval"
        raise ValueError(msg)
    if existing.get("reviewed_by") == approver_id:
        msg = "Second approver must be a different person from the reviewer"
        raise ValueError(msg)

    card_model = dict_to_agent_card(existing["card"])
    ext = extract_servicing_extension(card_model)
    _validate_skills_have_policy_entries(store, card_model, ext)

    if decision == "send_back":
        if not reason or not reason.strip():
            msg = "A reason is required when sending a catalog review back"
            raise ValueError(msg)
        await store.backend.update_rows(
            "catalog",
            where={"name": name},
            values={
                "status": "pending",
                "second_approved_by": None,
                "send_back_reason": reason.strip(),
                "updated_at": utc_now_iso(),
            },
        )
        await store.record_event(
            request_id=request_id,
            event_type="catalog_sent_back",
            actor_kind="staff",
            actor_id=approver_id,
            identity_token=identity_token,
            data={
                "agent": name,
                "reason": reason.strip(),
                "broad_personal_data": bool(existing.get("broad_personal_data")),
            },
        )
    elif decision == "approve":
        card_sha = str(existing.get("card_sha") or "")
        image_digest = str(existing.get("image_digest") or "")
        reviewer_id = str(existing.get("reviewed_by") or "")
        await store.backend.update_rows(
            "catalog",
            where={"name": name},
            values={
                "status": "approved",
                "second_approved_by": approver_id,
                "send_back_reason": None,
                "updated_at": utc_now_iso(),
            },
        )
        await store.record_event(
            request_id=request_id,
            event_type="catalog_second_approval",
            actor_kind="staff",
            actor_id=approver_id,
            identity_token=identity_token,
            data={
                "agent": name,
                "status": "approved",
                "reviewer": reviewer_id,
                "second_approver": approver_id,
                "card_sha": card_sha,
                "image_digest": image_digest,
            },
            versions={
                "card_sha": card_sha,
                "image_digest": image_digest,
            },
        )
    else:
        msg = f"Unsupported second-approval decision: {decision!r}"
        raise ValueError(msg)

    updated = await store.backend.select_one("catalog", where={"name": name})
    return dict(updated or {})


async def suspend_catalog_agent(
    store: ControlPlaneStore,
    *,
    name: str,
    staff_id: str,
    reason: str = "incident_reported",
    request_id: str = "req_catalog",
    identity_token: str | None = None,
) -> dict[str, Any]:
    """Suspend an agent and publish SHA-256 hashes of its keys (`/catalog/{name}/suspend`)."""
    existing = await store.backend.select_one("catalog", where={"name": name})
    if existing is None:
        msg = f"Agent {name!r} not found in catalog"
        raise KeyError(msg)

    now_iso = utc_now_iso()
    await store.backend.update_rows(
        "catalog",
        where={"name": name},
        values={"status": "suspended", "updated_at": now_iso},
    )

    keys_to_revoke = get_all_keys_for_agent(name)
    if existing.get("kind") == "vendor":
        keys_to_revoke.append(f"vendor:{name}")

    key_hashes = [hash_key_material(kv) for kv in keys_to_revoke]
    for kh in key_hashes:
        already = await store.backend.select_one("revoked_keys", where={"key_hash": kh})
        if already is None:
            await store.backend.insert_row(
                "revoked_keys",
                {"key_hash": kh, "agent_name": name, "revoked_at": now_iso},
            )

    await store.record_event(
        request_id=request_id,
        event_type="catalog_suspended",
        actor_kind="staff",
        actor_id=staff_id,
        identity_token=identity_token,
        data={"agent": name, "reason": reason, "revoked_key_hashes": key_hashes},
    )
    updated = await store.backend.select_one("catalog", where={"name": name})
    return dict(updated or {})
