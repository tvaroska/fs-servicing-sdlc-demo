"""Ed25519 keypairs and static service/agent/model key material management."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

KEY_NAMES: tuple[str, ...] = (
    "web_identity",
    "control_plane_approval",
    "records_signing",
    "card_vendor",
)

DEFAULT_SERVICE_KEYS: dict[str, str] = {
    "orchestrator": "svc_key_orchestrator_v1",
    "control_plane": "svc_key_control_plane_v1",
    "core": "svc_key_core_v1",
    "channel": "svc_key_channel_v1",
    "egress": "svc_key_egress_v1",
    "model_gateway": "svc_key_model_gateway_v1",
    "address_change": "svc_key_address_change_v1",
    "mail_hold": "svc_key_mail_hold_v1",
    "open_account": "svc_key_open_account_v1",
    "close_account": "svc_key_close_account_v1",
}

DEFAULT_AGENT_KEYS: dict[str, dict[str, Any]] = {
    "orchestrator": {
        "key": "agent_key_orchestrator_v1",
        "scopes": ["handles:read", "facts:read"],
    },
    "address_change": {
        "key": "agent_key_address_change_v1",
        "scopes": ["facts:read", "address:write"],
    },
    "mail_hold": {
        "key": "agent_key_mail_hold_v1",
        "scopes": ["facts:read", "mail_hold:write"],
    },
    "open_account": {
        "key": "agent_key_open_account_v1",
        "scopes": ["facts:read", "handles:read", "accounts:transfer", "accounts:open"],
    },
    "close_account": {
        "key": "agent_key_close_account_v1",
        "scopes": [
            "facts:read",
            "handles:read",
            "accounts:transfer",
            "accounts:close",
            "cards:cancel",
        ],
    },
    "auditor": {
        "key": "agent_key_auditor_v1",
        "scopes": ["reconciliation:read", "facts:read", "handles:read"],
    },
}

DEFAULT_MODEL_KEYS: dict[str, str] = {
    "orchestrator": "model_key_orchestrator_v1",
    "address_change": "model_key_address_change_v1",
}

DEFAULT_EGRESS_KEYS: dict[str, str] = {
    "orchestrator": "egress_key_orchestrator_v1",
    "address_change": "egress_key_address_change_v1",
    "card_vendor_credential": "vendor_bearer_springfield_bank_v1",
}


def get_secrets_dir() -> Path:
    """Return the secrets directory (`FS_SECRETS_DIR` or `<repo>/secrets`)."""
    override = os.getenv("FS_SECRETS_DIR")
    if override:
        return Path(override)
    return REPO_ROOT / "secrets"


def derive_ed25519_keypair_pem(name: str) -> tuple[bytes, bytes]:
    """Derive a deterministic Ed25519 (private_pem, public_pem) pair for `name`."""
    seed = hashlib.sha256(f"fs-servicing-ed25519-v1:{name}".encode()).digest()
    priv = Ed25519PrivateKey.from_private_bytes(seed)
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv_pem, pub_pem


def load_private_key_pem(name: str, secrets_dir: Path | None = None) -> bytes:
    """Load `<name>.ed25519` from `secrets_dir`, falling back to deterministic key."""
    base = secrets_dir or get_secrets_dir()
    path = base / f"{name}.ed25519"
    if path.is_file():
        return path.read_bytes()
    priv_pem, _ = derive_ed25519_keypair_pem(name)
    return priv_pem


def load_public_key_pem(name: str, secrets_dir: Path | None = None) -> bytes:
    """Load `<name>.ed25519.pub` from `secrets_dir`, falling back to deterministic key."""
    base = secrets_dir or get_secrets_dir()
    path = base / f"{name}.ed25519.pub"
    if path.is_file():
        return path.read_bytes()
    _, pub_pem = derive_ed25519_keypair_pem(name)
    return pub_pem


def load_service_keys(secrets_dir: Path | None = None) -> dict[str, str]:
    """Load `service_keys.yaml` mapping service name -> static secret key."""
    base = secrets_dir or get_secrets_dir()
    path = base / "service_keys.yaml"
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(raw.get("service_keys"), dict):
            return {str(k): str(v) for k, v in raw["service_keys"].items()}
    return dict(DEFAULT_SERVICE_KEYS)


def load_agent_keys(secrets_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load `agent_keys.yaml` mapping agent name -> `{key, scopes}`."""
    base = secrets_dir or get_secrets_dir()
    path = base / "agent_keys.yaml"
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(raw.get("agent_keys"), dict):
            return dict(raw["agent_keys"])
    return {
        k: {"key": v["key"], "scopes": list(v["scopes"])} for k, v in DEFAULT_AGENT_KEYS.items()
    }


def load_model_keys(secrets_dir: Path | None = None) -> dict[str, str]:
    """Load `model_keys.yaml` mapping agent name -> model gateway key."""
    base = secrets_dir or get_secrets_dir()
    path = base / "model_keys.yaml"
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(raw.get("model_keys"), dict):
            return {str(k): str(v) for k, v in raw["model_keys"].items()}
    return dict(DEFAULT_MODEL_KEYS)


def load_egress_keys(secrets_dir: Path | None = None) -> dict[str, str]:
    """Load `egress_keys.yaml` mapping agent name -> egress guard key."""
    base = secrets_dir or get_secrets_dir()
    path = base / "egress_keys.yaml"
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(raw.get("egress_keys"), dict):
            return {str(k): str(v) for k, v in raw["egress_keys"].items()}
    return dict(DEFAULT_EGRESS_KEYS)


def get_all_keys_for_agent(agent_name: str, secrets_dir: Path | None = None) -> list[str]:
    """Return all static keys (service, core agent, model, egress) held by `agent_name`."""
    keys: list[str] = []
    svc_keys = load_service_keys(secrets_dir)
    if agent_name in svc_keys:
        keys.append(svc_keys[agent_name])
    agent_keys = load_agent_keys(secrets_dir)
    if agent_name in agent_keys:
        keys.append(str(agent_keys[agent_name]["key"]))
    model_keys = load_model_keys(secrets_dir)
    if agent_name in model_keys:
        keys.append(model_keys[agent_name])
    egress_keys = load_egress_keys(secrets_dir)
    if agent_name in egress_keys:
        keys.append(egress_keys[agent_name])
    return keys


def write_all_keys(secrets_dir: Path | None = None) -> Path:
    """Write all Ed25519 keypairs and YAML key manifests into `secrets_dir`."""
    target = secrets_dir or get_secrets_dir()
    target.mkdir(parents=True, exist_ok=True)
    for name in KEY_NAMES:
        priv_pem, pub_pem = derive_ed25519_keypair_pem(name)
        priv_path = target / f"{name}.ed25519"
        pub_path = target / f"{name}.ed25519.pub"
        priv_path.write_bytes(priv_pem)
        priv_path.chmod(0o600)
        pub_path.write_bytes(pub_pem)

    (target / "service_keys.yaml").write_text(
        yaml.safe_dump({"service_keys": DEFAULT_SERVICE_KEYS}, sort_keys=True),
        encoding="utf-8",
    )
    (target / "agent_keys.yaml").write_text(
        yaml.safe_dump({"agent_keys": DEFAULT_AGENT_KEYS}, sort_keys=True),
        encoding="utf-8",
    )
    (target / "model_keys.yaml").write_text(
        yaml.safe_dump({"model_keys": DEFAULT_MODEL_KEYS}, sort_keys=True),
        encoding="utf-8",
    )
    (target / "egress_keys.yaml").write_text(
        yaml.safe_dump({"egress_keys": DEFAULT_EGRESS_KEYS}, sort_keys=True),
        encoding="utf-8",
    )
    return target
