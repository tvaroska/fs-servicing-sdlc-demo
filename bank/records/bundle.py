"""Detached Ed25519-signed compliance JSON bundle emission and verification."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bank.common import keys as bank_keys
from bank.common.canonical import canonicalize_value, sha256_canonical
from bank.records.chain import sign_event_hash, verify_event_signature

BUNDLE_SCHEMA = "fs-servicing.compliance_bundle.v1"
DETACHED_SIG_SCHEMA = "fs-servicing.detached_sig.v1"
DEFAULT_BUNDLE_SIGNER = "deployer"


def default_signature_path(bundle_path: Path) -> Path:
    """Return the conventional detached `.sig` path alongside `bundle_path`."""
    return Path(f"{bundle_path}.sig")


def build_compliance_bundle(
    report: Mapping[str, Any], *, source: Mapping[str, Any] | None = None,
    generated_at: str | None = None, signer: str = DEFAULT_BUNDLE_SIGNER,
) -> dict[str, Any]:
    """Construct the canonical compliance bundle payload from an auditor report."""
    ts = generated_at or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    raw = {
        "schema": BUNDLE_SCHEMA, "generated_at": ts, "signer": signer,
        "source": dict(source or {}), "report": dict(report),
    }
    norm = canonicalize_value(raw)
    return dict(norm) if isinstance(norm, Mapping) else raw


def sign_compliance_bundle(
    bundle: Mapping[str, Any], *, signing_key_name: str | None = None,
    private_key_pem: bytes | None = None, secrets_dir: Path | None = None,
) -> dict[str, Any]:
    """Produce a detached Ed25519 signature object over `sha256_canonical(bundle)`."""
    key_name = signing_key_name or str(bundle.get("signer") or DEFAULT_BUNDLE_SIGNER)
    priv_pem = private_key_pem or bank_keys.load_private_key_pem(key_name, secrets_dir)
    digest = sha256_canonical(dict(bundle))
    return {
        "schema": DETACHED_SIG_SCHEMA, "alg": "Ed25519", "key_name": key_name,
        "payload_sha256": digest, "signature": sign_event_hash(digest, private_key_pem=priv_pem),
    }


def write_signed_compliance_bundle(
    bundle_path: Path, report: Mapping[str, Any], *, source: Mapping[str, Any] | None = None,
    signing_key_name: str = DEFAULT_BUNDLE_SIGNER, private_key_pem: bytes | None = None,
    secrets_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Write `<bundle_path>` and detached `<bundle_path>.sig` deterministically."""
    bundle = build_compliance_bundle(report, source=source, signer=signing_key_name)
    sig = sign_compliance_bundle(
        bundle, signing_key_name=signing_key_name,
        private_key_pem=private_key_pem, secrets_dir=secrets_dir,
    )
    sig_path = default_signature_path(bundle_path)
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    sig_path.write_text(json.dumps(sig, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return bundle_path, sig_path


def verify_compliance_bundle_data(
    bundle: Mapping[str, Any], sig_data: Mapping[str, Any], *,
    public_key_pem: bytes | None = None, secrets_dir: Path | None = None,
) -> dict[str, Any]:
    """Deterministically verify a compliance bundle against its detached Ed25519 signature."""
    errors: list[str] = []
    schema, signer = str(bundle.get("schema") or ""), str(bundle.get("signer") or "").strip()
    report = bundle.get("report")
    if schema != BUNDLE_SCHEMA:
        errors.append(f"Unexpected bundle schema {schema!r}")
    if not signer:
        errors.append("Bundle missing 'signer'")
    if not isinstance(report, Mapping):
        errors.append("Bundle missing 'report' object")
    if str(sig_data.get("schema") or "") != DETACHED_SIG_SCHEMA:
        errors.append("Unexpected detached signature schema")
    if str(sig_data.get("alg") or "") != "Ed25519":
        errors.append(f"Unsupported signature algorithm {sig_data.get('alg')!r}")
    if signer and str(sig_data.get("key_name") or "").strip() != signer:
        errors.append("Signature key_name does not match bundle signer")
    actual_sha256 = sha256_canonical(dict(bundle))
    if str(sig_data.get("payload_sha256") or "") != actual_sha256:
        errors.append("Bundle payload_sha256 mismatch")

    pub_pem = public_key_pem
    if pub_pem is None and signer:
        if signer not in bank_keys.KEY_NAMES:
            errors.append(f"Unknown bundle signer {signer!r}")
        else:
            try:
                pub_pem = bank_keys.load_public_key_pem(signer, secrets_dir)
            except bank_keys.MissingKeyMaterialError as exc:
                errors.append(str(exc))
    if pub_pem is not None:
        try:
            ok = verify_event_signature(
                actual_sha256, str(sig_data.get("signature") or ""), public_key_pem=pub_pem
            )
        except (ValueError, TypeError) as exc:
            errors.append(f"Invalid public key PEM: {exc}")
        else:
            if not ok:
                errors.append("Detached Ed25519 signature verification failed")

    return {
        "valid": not errors, "schema": schema, "signer": signer, "payload_sha256": actual_sha256,
        "report_passed": bool(report.get("passed")) if isinstance(report, Mapping) else False,
        "errors": errors,
    }


def _read_json_obj(path: Path, label: str) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"{label} file not found: {path.name}"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"Invalid JSON in {label} file {path.name}: {exc}"
    return (parsed, None) if isinstance(parsed, dict) else (None, f"{label} must be a JSON object")


def verify_compliance_bundle(
    bundle_path: Path, *, sig_path: Path | None = None,
    public_key_pem: bytes | None = None, secrets_dir: Path | None = None,
) -> dict[str, Any]:
    """Load `<bundle_path>` and `<bundle_path>.sig` and verify the detached signature."""
    b_data, b_err = _read_json_obj(bundle_path, "Bundle")
    s_data, s_err = _read_json_obj(sig_path or default_signature_path(bundle_path), "Signature")
    if b_err or s_err or b_data is None or s_data is None:
        errs = [e for e in (b_err, s_err) if e]
        return {
            "valid": False, "schema": "", "signer": "", "payload_sha256": "",
            "report_passed": False, "errors": errs,
        }
    return verify_compliance_bundle_data(
        b_data, s_data, public_key_pem=public_key_pem, secrets_dir=secrets_dir
    )
