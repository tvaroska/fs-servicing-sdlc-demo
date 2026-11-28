"""Catalog lifecycle: deploy registration, vendor JWS check, policy check, dual sign-off."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from a2a.types import AgentCard
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from bank.common.canonical import canonical_json, sha256_canonical
from bank.common.events import (
    CatalogBaselineApprovedEventData,
    CatalogRegisteredEventData,
    CatalogReviewedEventData,
    CatalogSecondApprovalEventData,
    CatalogSentBackEventData,
    CatalogSuspendedEventData,
)
from bank.common.keys import (
    REPO_ROOT,
    get_all_keys_for_agent,
    hash_key_material,
    load_private_key_pem,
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

    async with store.backend.transaction() as tx:
        existing = await tx.select_one("catalog", where={"name": card_model.name})
        if existing is not None:
            if existing.get("kind") == "vendor":
                msg = (
                    f"Cannot overwrite vendor catalog entry {card_model.name!r} "
                    "with unsigned internal registration"
                )
                raise ValueError(msg)
            unchanged = (
                existing.get("card_sha") == card_sha
                and existing.get("image_digest") == image_digest
            )
            new_status = str(existing["status"]) if unchanged else "pending"
            baseline_locked = bool(existing.get("baseline_locked", False)) or not unchanged
            await tx.update_rows(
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
                    "baseline_locked": baseline_locked,
                    "reviewed_by": existing.get("reviewed_by") if unchanged else None,
                    "second_approved_by": (
                        existing.get("second_approved_by") if unchanged else None
                    ),
                    "send_back_reason": existing.get("send_back_reason") if unchanged else None,
                    "updated_at": utc_now_iso(),
                },
            )
            row = await tx.select_one("catalog", where={"name": card_model.name})
        else:
            row = await tx.insert_row(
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
                    "baseline_locked": False,
                    "reviewed_by": None,
                    "second_approved_by": None,
                    "send_back_reason": None,
                    "updated_at": utc_now_iso(),
                },
            )

    await store.record_event(
        request_id=request_id,
        event_type="catalog_registered",
        data=CatalogRegisteredEventData(
            agent=card_model.name,
            kind="internal",
            card_sha=card_sha,
            image_digest=image_digest,
            status=str(row["status"]) if row else "pending",
        ),
        versions={
            "card_sha": card_sha,
            "image_digest": image_digest,
        },
    )
    return dict(row or {})


def sign_baseline_manifest(
    manifest: Mapping[str, Any],
    *,
    deployer_private_key_pem: bytes | None = None,
) -> dict[str, Any]:
    """Sign a canonical deployment baseline manifest with `deployer.ed25519`."""
    priv_pem = deployer_private_key_pem or load_private_key_pem("deployer")
    priv_key = serialization.load_pem_private_key(priv_pem, password=None)
    if not isinstance(priv_key, Ed25519PrivateKey):
        msg = "deployer private key is not an Ed25519 key"
        raise ValueError(msg)
    manifest_dict = dict(manifest)
    sig_bytes = priv_key.sign(canonical_json(manifest_dict).encode("utf-8"))
    sig_b64 = base64.urlsafe_b64encode(sig_bytes).rstrip(b"=").decode("ascii")
    return {
        "manifest": manifest_dict,
        "signature": sig_b64,
    }


def _verify_baseline_manifest_signature(
    manifest: Mapping[str, Any],
    signature: str,
    *,
    deployer_public_key_pem: bytes | None = None,
) -> None:
    if not signature or not signature.strip():
        msg = "Missing deployer signature on baseline manifest"
        raise ValueError(msg)
    pub_pem = deployer_public_key_pem or load_public_key_pem("deployer")
    pub_key = serialization.load_pem_public_key(pub_pem)
    if not isinstance(pub_key, Ed25519PublicKey):
        msg = "deployer public key is not an Ed25519 key"
        raise ValueError(msg)
    padded = signature.strip() + "=" * (-len(signature.strip()) % 4)
    try:
        sig_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        pub_key.verify(sig_bytes, canonical_json(dict(manifest)).encode("utf-8"))
    except (InvalidSignature, ValueError, TypeError) as exc:
        msg = "Invalid deployer signature on baseline manifest"
        raise ValueError(msg) from exc


class BaselineConflictError(ValueError):
    """Raised when a baseline manifest would overwrite a suspended, reviewed, or modified row."""


class CatalogConflictError(ValueError):
    """Raised when a catalog review/approval targets a stale `card_sha` or invalid state."""


def _check_baseline_overwrite_allowed(
    existing: Mapping[str, Any] | None,
    *,
    name: str,
    expected_kind: str,
    card_sha: str,
    image_digest: str,
    approved_scopes: Mapping[str, list[str]],
) -> bool:
    """Validate whether `existing` may be initialized or idempotently matched by baseline.

    Returns `True` when `existing` is already an identical baseline-approved row (idempotent no-op),
    `False` when `existing` should be inserted or promoted from an identical initial pending row,
    or raises `BaselineConflictError` / `ValueError` on any conflict.
    """
    if existing is None:
        return False
    if existing.get("kind") != expected_kind:
        msg = (
            f"Cannot overwrite {existing.get('kind')!r} catalog entry {name!r} as {expected_kind!r}"
        )
        raise ValueError(msg)
    if existing.get("status") == "suspended":
        msg = f"Cannot overwrite suspended catalog entry {name!r} with baseline manifest"
        raise BaselineConflictError(msg)
    if existing.get("second_approved_by") is not None:
        msg = f"Cannot overwrite four-eyes approved catalog entry {name!r} with baseline manifest"
        raise BaselineConflictError(msg)
    if existing.get("reviewed_by") not in {None, "deployer"}:
        msg = f"Cannot overwrite reviewed catalog entry {name!r} with baseline manifest"
        raise BaselineConflictError(msg)
    if (
        existing.get("reviewed_by") == "deployer"
        and existing.get("status") == "approved"
        and existing.get("card_sha") == card_sha
        and existing.get("image_digest") == image_digest
    ):
        if dict(existing.get("approved_scopes") or {}) != dict(approved_scopes):
            msg = f"Baseline approved_scopes differs from existing baseline row {name!r}"
            raise BaselineConflictError(msg)
        return True
    if bool(existing.get("baseline_locked", False)):
        msg = (
            f"Cannot apply baseline manifest to post-baseline catalog entry {name!r}; "
            "four-eyes review is required for post-baseline changes"
        )
        raise BaselineConflictError(msg)
    if existing.get("card_sha") != card_sha or existing.get("image_digest") != image_digest:
        msg = (
            f"Baseline card_sha or image_digest differs from existing catalog row {name!r}; "
            "four-eyes review is required for post-baseline changes"
        )
        raise BaselineConflictError(msg)
    return False


async def verify_and_apply_baseline(
    store: ControlPlaneStore,
    *,
    manifest: Mapping[str, Any],
    signature: str,
    request_id: str = "req_deploy",
) -> list[dict[str, Any]]:
    """Verify deployer Ed25519 signature and activate baseline agents (`actor=deployer`)."""
    _verify_baseline_manifest_signature(manifest, signature)
    if int(manifest.get("version") or 0) != 1:
        msg = f"Unsupported baseline manifest version: {manifest.get('version')!r}"
        raise ValueError(msg)

    staged: list[tuple[dict[str, Any] | None, bool, dict[str, Any]]] = []

    for entry in manifest.get("internal_agents") or ():
        card_model = dict_to_agent_card(entry["card"])
        ext = extract_servicing_extension(card_model)
        _validate_skills_have_policy_entries(store, card_model, ext)
        card_dict = agent_card_to_dict(card_model)
        actual_sha = sha256_canonical(card_dict)
        if actual_sha != str(entry.get("card_sha") or ""):
            msg = f"Baseline card_sha mismatch for internal agent {card_model.name!r}"
            raise ValueError(msg)
        image_digest = str(entry.get("image_digest") or "").strip()
        if not image_digest:
            msg = f"Baseline image_digest missing for internal agent {card_model.name!r}"
            raise ValueError(msg)
        raw_scopes = dict(entry.get("approved_scopes") or {})
        normalized_scopes = {sk: list(raw_scopes.get(sk, [])) for sk in ext.skills}
        if _detect_broad_personal_data(normalized_scopes, set(ext.skills.keys())):
            msg = f"Baseline refuses broad_personal_data scope on {card_model.name!r}"
            raise ValueError(msg)

        existing = await store.backend.select_one("catalog", where={"name": card_model.name})
        unchanged_baseline = _check_baseline_overwrite_allowed(
            existing,
            name=card_model.name,
            expected_kind="internal",
            card_sha=actual_sha,
            image_digest=image_digest,
            approved_scopes=normalized_scopes,
        )
        row_vals: dict[str, Any] = {
            "name": card_model.name,
            "kind": "internal",
            "status": "approved",
            "card": card_dict,
            "card_sha": actual_sha,
            "image_digest": image_digest,
            "approved_scopes": normalized_scopes,
            "broad_personal_data": False,
            "baseline_locked": True,
            "reviewed_by": "deployer",
            "second_approved_by": None,
            "send_back_reason": None,
            "updated_at": utc_now_iso(),
        }
        staged.append((existing, unchanged_baseline, row_vals))

    for entry in manifest.get("vendor_cards") or ():
        card_model = dict_to_agent_card(entry["card"])
        ext = extract_servicing_extension(card_model)
        _validate_skills_have_policy_entries(store, card_model, ext)
        pub_pem = _load_vendor_public_key(card_model.name, store.vendors_path)
        if not verify_agent_card_signature(card_model, pub_pem):
            msg = f"Invalid Ed25519 JWS signature on baseline vendor card {card_model.name!r}"
            raise ValueError(msg)
        card_dict = agent_card_to_dict(card_model)
        actual_sha = sha256_canonical({k: v for k, v in card_dict.items() if k != "signatures"})
        if actual_sha != str(entry.get("card_sha") or ""):
            msg = f"Baseline card_sha mismatch for vendor card {card_model.name!r}"
            raise ValueError(msg)
        image_digest = str(entry.get("image_digest") or f"vendor:{card_model.version}").strip()
        raw_scopes = dict(entry.get("approved_scopes") or {})
        normalized_scopes = {sk: list(raw_scopes.get(sk, [])) for sk in ext.skills}
        if _detect_broad_personal_data(normalized_scopes, set(ext.skills.keys())):
            msg = f"Baseline refuses broad_personal_data scope on vendor {card_model.name!r}"
            raise ValueError(msg)

        existing = await store.backend.select_one("catalog", where={"name": card_model.name})
        unchanged_baseline = _check_baseline_overwrite_allowed(
            existing,
            name=card_model.name,
            expected_kind="vendor",
            card_sha=actual_sha,
            image_digest=image_digest,
            approved_scopes=normalized_scopes,
        )
        vendor_vals: dict[str, Any] = {
            "name": card_model.name,
            "kind": "vendor",
            "status": "approved",
            "card": card_dict,
            "card_sha": actual_sha,
            "image_digest": image_digest,
            "approved_scopes": normalized_scopes,
            "broad_personal_data": False,
            "baseline_locked": True,
            "reviewed_by": "deployer",
            "second_approved_by": None,
            "send_back_reason": None,
            "updated_at": utc_now_iso(),
        }
        staged.append((existing, unchanged_baseline, vendor_vals))

    applied: list[dict[str, Any]] = []
    for existing, unchanged_baseline, values in staged:
        if unchanged_baseline and existing is not None:
            applied.append(dict(existing))
            continue
        name = str(values["name"])
        if existing is not None:
            await store.backend.update_rows("catalog", where={"name": name}, values=values)
            row = await store.backend.select_one("catalog", where={"name": name})
        else:
            row = await store.backend.insert_row("catalog", values)

        await store.record_event(
            request_id=request_id,
            event_type="catalog_baseline_approved",
            actor_kind="service",
            actor_id="deployer",
            data=CatalogBaselineApprovedEventData(
                agent=name,
                kind=str(values["kind"]),
                card_sha=str(values["card_sha"]),
                image_digest=str(values["image_digest"]),
                approved_scopes=dict(values["approved_scopes"]),
            ),
            versions={
                "card_sha": values["card_sha"],
                "image_digest": values["image_digest"],
            },
        )
        applied.append(dict(row or {}))

    return applied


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

    image_digest = f"vendor:{card_model.version}"
    async with store.backend.transaction() as tx:
        existing = await tx.select_one("catalog", where={"name": card_model.name})
        if existing is not None:
            unchanged = (
                existing.get("card_sha") == card_sha
                and existing.get("image_digest") == image_digest
                and existing.get("status") == "pending"
                and existing.get("reviewed_by") is None
                and existing.get("second_approved_by") is None
            )
            baseline_locked = bool(existing.get("baseline_locked", False)) or not unchanged
        else:
            baseline_locked = False
        values = {
            "name": card_model.name,
            "kind": "vendor",
            "status": "pending",
            "card": card_dict,
            "card_sha": card_sha,
            "image_digest": image_digest,
            "approved_scopes": default_scopes,
            "broad_personal_data": False,
            "baseline_locked": baseline_locked,
            "reviewed_by": None,
            "second_approved_by": None,
            "send_back_reason": None,
            "updated_at": utc_now_iso(),
        }
        if existing is not None:
            await tx.update_rows("catalog", where={"name": card_model.name}, values=values)
            row = await tx.select_one("catalog", where={"name": card_model.name})
        else:
            row = await tx.insert_row("catalog", values)

    await store.record_event(
        request_id=request_id,
        event_type="catalog_registered",
        actor_kind="staff",
        actor_id=staff_id,
        identity_token=identity_token,
        data=CatalogRegisteredEventData(
            agent=card_model.name,
            kind="vendor",
            card_sha=card_sha,
            version=card_model.version,
            status="pending",
        ),
    )
    return dict(row or {})


async def review_catalog_agent(
    store: ControlPlaneStore,
    *,
    name: str,
    reviewer_id: str,
    decision: str,
    data_scopes: Mapping[str, list[str]],
    expected_card_sha: str | None = None,
    request_id: str = "req_catalog",
    identity_token: str | None = None,
) -> dict[str, Any]:
    """Record `risk` review (`Dana`) atomically bound to `expected_card_sha`."""
    async with store.backend.transaction() as tx:
        existing = await tx.select_one("catalog", where={"name": name})
        if existing is None:
            msg = f"Agent {name!r} not found in catalog"
            raise KeyError(msg)
        if existing.get("status") != "pending":
            msg = (
                f"Agent {name!r} must be in 'pending' state to review "
                f"(found {existing.get('status')!r})"
            )
            raise CatalogConflictError(msg)
        card_sha = str(existing.get("card_sha") or "")
        if expected_card_sha is not None and card_sha != expected_card_sha:
            msg = (
                f"Agent {name!r} card_sha changed before review "
                f"(expected {expected_card_sha!r}, found {card_sha!r})"
            )
            raise CatalogConflictError(msg)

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
        await tx.update_rows(
            "catalog",
            where={"name": name},
            values={
                "status": new_status,
                "approved_scopes": normalized_scopes,
                "broad_personal_data": broad_flag,
                "baseline_locked": True,
                "reviewed_by": reviewer_id,
                "send_back_reason": None,
                "updated_at": utc_now_iso(),
            },
        )
        updated = await tx.select_one("catalog", where={"name": name})
        image_digest = str(existing.get("image_digest") or "")

    await store.record_event(
        request_id=request_id,
        event_type="catalog_reviewed",
        actor_kind="staff",
        actor_id=reviewer_id,
        identity_token=identity_token,
        data=CatalogReviewedEventData(
            agent=name,
            decision=decision,
            reviewer=reviewer_id,
            card_sha=card_sha,
            image_digest=image_digest,
            broad_personal_data=broad_flag,
            approved_scopes=normalized_scopes,
        ),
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
    expected_card_sha: str | None = None,
    request_id: str = "req_catalog",
    identity_token: str | None = None,
) -> dict[str, Any]:
    """Record `coo` second approval or send-back atomically bound to `expected_card_sha`."""
    if decision not in {"approve", "send_back"}:
        msg = f"Unsupported second-approval decision: {decision!r}"
        raise ValueError(msg)
    if decision == "send_back" and (not reason or not reason.strip()):
        msg = "A reason is required when sending a catalog review back"
        raise ValueError(msg)

    async with store.backend.transaction() as tx:
        existing = await tx.select_one("catalog", where={"name": name})
        if existing is None:
            msg = f"Agent {name!r} not found in catalog"
            raise KeyError(msg)
        if existing.get("status") != "reviewed":
            msg = f"Agent {name!r} must be in 'reviewed' state before second approval"
            raise CatalogConflictError(msg)
        card_sha = str(existing.get("card_sha") or "")
        if expected_card_sha is not None and card_sha != expected_card_sha:
            msg = (
                f"Agent {name!r} card_sha changed before second approval "
                f"(expected {expected_card_sha!r}, found {card_sha!r})"
            )
            raise CatalogConflictError(msg)
        reviewer_id = str(existing.get("reviewed_by") or "")
        if reviewer_id == approver_id:
            msg = "Second approver must be a different person from the reviewer"
            raise ValueError(msg)
        if not reviewer_id:
            msg = f"Agent {name!r} has no recorded first reviewer"
            raise CatalogConflictError(msg)

        card_model = dict_to_agent_card(existing["card"])
        ext = extract_servicing_extension(card_model)
        _validate_skills_have_policy_entries(store, card_model, ext)

        image_digest = str(existing.get("image_digest") or "")
        broad_flag = bool(existing.get("broad_personal_data"))
        if decision == "send_back":
            await tx.update_rows(
                "catalog",
                where={"name": name},
                values={
                    "status": "pending",
                    "baseline_locked": True,
                    "second_approved_by": None,
                    "send_back_reason": (reason or "").strip(),
                    "updated_at": utc_now_iso(),
                },
            )
        else:
            await tx.update_rows(
                "catalog",
                where={"name": name},
                values={
                    "status": "approved",
                    "baseline_locked": True,
                    "second_approved_by": approver_id,
                    "send_back_reason": None,
                    "updated_at": utc_now_iso(),
                },
            )
        updated = await tx.select_one("catalog", where={"name": name})

    if decision == "send_back":
        await store.record_event(
            request_id=request_id,
            event_type="catalog_sent_back",
            actor_kind="staff",
            actor_id=approver_id,
            identity_token=identity_token,
            data=CatalogSentBackEventData(
                agent=name,
                reason=(reason or "").strip(),
                broad_personal_data=broad_flag,
            ),
        )
    else:
        await store.record_event(
            request_id=request_id,
            event_type="catalog_second_approval",
            actor_kind="staff",
            actor_id=approver_id,
            identity_token=identity_token,
            data=CatalogSecondApprovalEventData(
                agent=name,
                status="approved",
                reviewer=reviewer_id,
                second_approver=approver_id,
                card_sha=card_sha,
                image_digest=image_digest,
            ),
            versions={
                "card_sha": card_sha,
                "image_digest": image_digest,
            },
        )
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
        values={"status": "suspended", "baseline_locked": True, "updated_at": now_iso},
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
        data=CatalogSuspendedEventData(
            agent=name,
            reason=reason,
            revoked_key_hashes=key_hashes,
        ),
    )
    updated = await store.backend.select_one("catalog", where={"name": name})
    return dict(updated or {})
