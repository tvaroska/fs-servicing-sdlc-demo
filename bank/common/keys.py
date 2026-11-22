"""Ed25519 keypairs and static service/agent/model key material management.

All keys are generated randomly via `scripts/gen_keys.py` (`Ed25519PrivateKey.generate()`
and `secrets.token_urlsafe(32)`) and written with mode `0600` to `secrets/` (gitignored).
There are zero deterministic seeds and zero fallback key constants in the repository:
all loaders fail closed with `MissingKeyMaterialError` when key files are missing.
"""

from __future__ import annotations

import hashlib
import os
import secrets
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
    "deployer",
    "anchor_writer",
)

SERVICE_NAMES: tuple[str, ...] = (
    "orchestrator",
    "control_plane",
    "records",
    "core",
    "channel",
    "egress",
    "model_gateway",
    "registrar",
    "auditor",
    "anchor_writer",
    "address_change",
    "mail_hold",
    "open_account",
    "close_account",
)

AGENT_SCOPES: dict[str, list[str]] = {
    "orchestrator": ["handles:read", "facts:read"],
    "control_plane": ["facts:read", "handles:read"],
    "egress": ["handles:read"],
    "address_change": ["facts:read", "address:write"],
    "mail_hold": ["facts:read", "mail_hold:write"],
    "open_account": [
        "facts:read",
        "handles:read",
        "accounts:transfer",
        "accounts:open",
    ],
    "close_account": [
        "facts:read",
        "handles:read",
        "accounts:transfer",
        "accounts:close",
        "cards:cancel",
    ],
    "auditor": ["reconciliation:read", "facts:read", "handles:read"],
}

MODEL_AGENT_NAMES: tuple[str, ...] = (
    "orchestrator",
    "address_change",
)

SPECIALIST_SERVICE_NAMES: tuple[str, ...] = (
    "address_change",
    "mail_hold",
    "open_account",
    "close_account",
)

EGRESS_KEY_NAMES: tuple[str, ...] = (
    "orchestrator",
    "address_change",
    "control_plane",
    "records",
    "auditor",
    "card_vendor_credential",
    "phone_simulator_credential",
)


class MissingKeyMaterialError(RuntimeError):
    """Raised when required key files in `secrets/` are missing or malformed."""


def _missing_error(path: Path, detail: str = "") -> MissingKeyMaterialError:
    suffix = f" ({detail})" if detail else ""
    return MissingKeyMaterialError(
        f"Missing or invalid key file {path}{suffix}. "
        "Run `python scripts/gen_keys.py` before starting services."
    )


def get_secrets_dir() -> Path:
    """Return the secrets directory (`FS_SECRETS_DIR` or `<repo>/secrets`)."""
    override = os.getenv("FS_SECRETS_DIR")
    if override:
        return Path(override)
    return REPO_ROOT / "secrets"


def generate_ed25519_keypair_pem() -> tuple[bytes, bytes]:
    """Generate a fresh random Ed25519 `(private_pem, public_pem)` pair."""
    priv = Ed25519PrivateKey.generate()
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


_PEM_CACHE: dict[Path, tuple[tuple[int, int], bytes]] = {}
_YAML_CACHE: dict[tuple[str, Path], tuple[tuple[tuple[str, int, int], ...], Any]] = {}


def _stat_signature(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _services_dir_signature(base: Path) -> tuple[tuple[str, int, int], ...]:
    services_dir = base / "services"
    if not services_dir.is_dir():
        return ()
    entries: list[tuple[str, int, int]] = []
    for p in sorted(services_dir.glob("*.yaml")):
        sig = _stat_signature(p)
        if sig is not None:
            entries.append((p.name, sig[0], sig[1]))
    return tuple(entries)


def _read_cached_pem(path: Path, empty_label: str) -> bytes:
    resolved = path.resolve()
    sig = _stat_signature(resolved)
    if sig is None or not resolved.is_file():
        _PEM_CACHE.pop(resolved, None)
        raise _missing_error(path)
    cached = _PEM_CACHE.get(resolved)
    if cached is not None and cached[0] == sig:
        return cached[1]
    data = resolved.read_bytes()
    if not data.strip():
        raise _missing_error(path, empty_label)
    _PEM_CACHE[resolved] = (sig, data)
    return data


def load_private_key_pem(name: str, secrets_dir: Path | None = None) -> bytes:
    """Load `<name>.ed25519` from `secrets_dir`, failing closed if missing."""
    base = secrets_dir or get_secrets_dir()
    return _read_cached_pem(base / f"{name}.ed25519", "empty private key file")


def load_public_key_pem(name: str, secrets_dir: Path | None = None) -> bytes:
    """Load `<name>.ed25519.pub` from `secrets_dir`, failing closed if missing."""
    base = secrets_dir or get_secrets_dir()
    return _read_cached_pem(base / f"{name}.ed25519.pub", "empty public key file")


def _iter_scoped_service_bundles(base: Path) -> list[tuple[str, dict[str, Any]]]:
    resolved = base.resolve()
    sig = _services_dir_signature(resolved)
    if not sig:
        return []
    cache_key = ("scoped_bundles", resolved)
    cached = _YAML_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        result_cached: list[tuple[str, dict[str, Any]]] = cached[1]
        return result_cached
    bundles: list[tuple[str, dict[str, Any]]] = []
    for p in sorted((resolved / "services").glob("*.yaml")):
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if isinstance(raw, dict):
            bundles.append((p.stem, raw))
    _YAML_CACHE[cache_key] = (sig, bundles)
    return bundles


def load_service_keys(secrets_dir: Path | None = None) -> dict[str, str]:
    """Load `service_keys.yaml` (or per-service `services/<name>.yaml`) mapping service -> key."""
    base = secrets_dir or get_secrets_dir()
    resolved_base = base.resolve()
    path = base / "service_keys.yaml"
    file_sig = _stat_signature(path)
    if file_sig is None or not path.is_file():
        scoped = {
            name: str(bundle["service_key"])
            for name, bundle in _iter_scoped_service_bundles(base)
            if str(bundle.get("service_key") or "").strip()
        }
        if scoped:
            return dict(scoped)
        raise _missing_error(path)
    sig_tuple = ((path.name, file_sig[0], file_sig[1]),)
    cache_key = ("service_keys", resolved_base)
    cached = _YAML_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_tuple:
        cached_map: dict[str, str] = cached[1]
        return dict(cached_map)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mapping = raw.get("service_keys")
    if not isinstance(mapping, dict) or not mapping:
        raise _missing_error(path, "missing 'service_keys' mapping")
    result = {str(k): str(v) for k, v in mapping.items() if str(v).strip()}
    missing_svcs = [s for s in SERVICE_NAMES if s not in result]
    if missing_svcs:
        raise _missing_error(path, f"missing service keys for {missing_svcs}")
    _YAML_CACHE[cache_key] = (sig_tuple, result)
    return dict(result)


def load_agent_keys(secrets_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load `agent_keys.yaml` (or `services/<name>.yaml`) mapping agent -> `{key, scopes}`."""
    base = secrets_dir or get_secrets_dir()
    resolved_base = base.resolve()
    path = base / "agent_keys.yaml"
    file_sig = _stat_signature(path)
    if file_sig is None or not path.is_file():
        scoped: dict[str, dict[str, Any]] = {}
        for name, bundle in _iter_scoped_service_bundles(base):
            ak = bundle.get("agent_key")
            if isinstance(ak, dict) and str(ak.get("key") or "").strip():
                scoped[name] = {
                    "key": str(ak["key"]),
                    "scopes": [str(s) for s in (ak.get("scopes") or [])],
                }
        if scoped:
            return scoped
        raise _missing_error(path)
    sig_tuple = ((path.name, file_sig[0], file_sig[1]),)
    cache_key = ("agent_keys", resolved_base)
    cached = _YAML_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_tuple:
        cached_map: dict[str, dict[str, Any]] = cached[1]
        return {k: {"key": v["key"], "scopes": list(v["scopes"])} for k, v in cached_map.items()}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mapping = raw.get("agent_keys")
    if not isinstance(mapping, dict) or not mapping:
        raise _missing_error(path, "missing 'agent_keys' mapping")
    result: dict[str, dict[str, Any]] = {}
    for k, v in mapping.items():
        if not isinstance(v, dict) or not str(v.get("key") or "").strip():
            raise _missing_error(path, f"invalid agent key entry for {k!r}")
        result[str(k)] = {
            "key": str(v["key"]),
            "scopes": [str(s) for s in (v.get("scopes") or [])],
        }
    missing_agents = [a for a in AGENT_SCOPES if a not in result]
    if missing_agents:
        raise _missing_error(path, f"missing agent keys for {missing_agents}")
    _YAML_CACHE[cache_key] = (sig_tuple, result)
    return {k: {"key": v["key"], "scopes": list(v["scopes"])} for k, v in result.items()}


def load_model_keys(secrets_dir: Path | None = None) -> dict[str, str]:
    """Load `model_keys.yaml` (or per-service `services/<name>.yaml`) mapping agent -> model key."""
    base = secrets_dir or get_secrets_dir()
    resolved_base = base.resolve()
    path = base / "model_keys.yaml"
    file_sig = _stat_signature(path)
    if file_sig is None or not path.is_file():
        scoped = {
            name: str(bundle["model_key"])
            for name, bundle in _iter_scoped_service_bundles(base)
            if str(bundle.get("model_key") or "").strip()
        }
        if scoped:
            return dict(scoped)
        raise _missing_error(path)
    sig_tuple = ((path.name, file_sig[0], file_sig[1]),)
    cache_key = ("model_keys", resolved_base)
    cached = _YAML_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_tuple:
        cached_map: dict[str, str] = cached[1]
        return dict(cached_map)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mapping = raw.get("model_keys")
    if not isinstance(mapping, dict) or not mapping:
        raise _missing_error(path, "missing 'model_keys' mapping")
    result = {str(k): str(v) for k, v in mapping.items() if str(v).strip()}
    missing_models = [m for m in MODEL_AGENT_NAMES if m not in result]
    if missing_models:
        raise _missing_error(path, f"missing model keys for {missing_models}")
    _YAML_CACHE[cache_key] = (sig_tuple, result)
    return dict(result)


def load_egress_keys(secrets_dir: Path | None = None) -> dict[str, str]:
    """Load `egress_keys.yaml` (or `services/<name>.yaml`) mapping agent -> egress key."""
    base = secrets_dir or get_secrets_dir()
    resolved_base = base.resolve()
    path = base / "egress_keys.yaml"
    file_sig = _stat_signature(path)
    if file_sig is None or not path.is_file():
        scoped: dict[str, str] = {}
        for name, bundle in _iter_scoped_service_bundles(base):
            if str(bundle.get("egress_key") or "").strip():
                scoped[name] = str(bundle["egress_key"])
            if str(bundle.get("card_vendor_credential") or "").strip():
                scoped["card_vendor_credential"] = str(bundle["card_vendor_credential"])
            if str(bundle.get("phone_simulator_credential") or "").strip():
                scoped["phone_simulator_credential"] = str(bundle["phone_simulator_credential"])
        if scoped:
            return dict(scoped)
        raise _missing_error(path)
    sig_tuple = ((path.name, file_sig[0], file_sig[1]),)
    cache_key = ("egress_keys", resolved_base)
    cached = _YAML_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig_tuple:
        cached_map: dict[str, str] = cached[1]
        return dict(cached_map)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mapping = raw.get("egress_keys")
    if not isinstance(mapping, dict) or not mapping:
        raise _missing_error(path, "missing 'egress_keys' mapping")
    result = {str(k): str(v) for k, v in mapping.items() if str(v).strip()}
    missing_egress = [e for e in EGRESS_KEY_NAMES if e not in result]
    if missing_egress:
        raise _missing_error(path, f"missing egress keys for {missing_egress}")
    _YAML_CACHE[cache_key] = (sig_tuple, result)
    return dict(result)


def hash_key_material(raw_key: str) -> str:
    """Return hex SHA-256 digest of a static service/agent/model/egress key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def load_allowed_a2a_caller_hashes(
    agent_name: str,
    secrets_dir: Path | None = None,
) -> dict[str, str]:
    """Return `{caller_name: sha256_key_hash}` permitted to invoke `agent_name` over A2A `POST /`.

    Specialist bundles store only the SHA-256 hash of `orchestrator`'s agent key (never the raw
    key) so least-privilege containers can authenticate callers without impersonating them.
    """
    base = secrets_dir or get_secrets_dir()
    for bundle_name, bundle in _iter_scoped_service_bundles(base):
        if bundle_name == agent_name:
            raw_hashes = bundle.get("allowed_caller_key_hashes")
            if isinstance(raw_hashes, dict) and raw_hashes:
                parsed = {
                    str(caller): str(digest)
                    for caller, digest in raw_hashes.items()
                    if str(digest).strip()
                }
                if parsed:
                    return parsed
    if agent_name == "orchestrator":
        svc_keys = load_service_keys(base)
        if "channel" not in svc_keys:
            raise _missing_error(base / "service_keys.yaml", "missing 'channel' service key")
        return {"channel": hash_key_material(svc_keys["channel"])}
    agent_keys = load_agent_keys(base)
    if "orchestrator" not in agent_keys:
        raise _missing_error(base / "agent_keys.yaml", "missing 'orchestrator' agent key")
    return {"orchestrator": hash_key_material(str(agent_keys["orchestrator"]["key"]))}


def load_customer_hmac_key(secrets_dir: Path | None = None) -> str:
    """Load `customer_hmac.key` (or `services/<name>.yaml` fallback), failing closed if missing."""
    base = secrets_dir or get_secrets_dir()
    path = base / "customer_hmac.key"
    if path.is_file():
        val = _read_cached_pem(path, "empty customer_hmac.key").decode("utf-8").strip()
        if val:
            return val
        raise _missing_error(path, "empty customer_hmac.key")
    for _, bundle in _iter_scoped_service_bundles(base):
        scoped = str(bundle.get("customer_hmac_key") or "").strip()
        if scoped:
            return scoped
    raise _missing_error(path)


def load_otp_hmac_key(secrets_dir: Path | None = None) -> str:
    """Load `otp_hmac.key` (or `services/control_plane.yaml`), failing closed if missing."""
    base = secrets_dir or get_secrets_dir()
    path = base / "otp_hmac.key"
    if path.is_file():
        val = _read_cached_pem(path, "empty otp_hmac.key").decode("utf-8").strip()
        if val:
            return val
        raise _missing_error(path, "empty otp_hmac.key")
    for _, bundle in _iter_scoped_service_bundles(base):
        scoped = str(bundle.get("otp_hmac_key") or "").strip()
        if scoped:
            return scoped
    raise _missing_error(path)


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


def require_service_keys_present(
    secrets_dir: Path | None = None,
    *,
    private_keys: tuple[str, ...] = (),
    public_keys: tuple[str, ...] = (),
    need_service_keys: bool = False,
    need_agent_keys: bool = False,
    need_model_keys: bool = False,
    need_egress_keys: bool = False,
    need_customer_hmac_key: bool = False,
    need_otp_hmac_key: bool = False,
) -> None:
    """Validate that required key files exist before a service starts."""
    for name in private_keys:
        load_private_key_pem(name, secrets_dir)
    for name in public_keys:
        load_public_key_pem(name, secrets_dir)
    if need_service_keys:
        load_service_keys(secrets_dir)
    if need_agent_keys:
        load_agent_keys(secrets_dir)
    if need_model_keys:
        load_model_keys(secrets_dir)
    if need_egress_keys:
        load_egress_keys(secrets_dir)
    if need_customer_hmac_key:
        load_customer_hmac_key(secrets_dir)
    if need_otp_hmac_key:
        load_otp_hmac_key(secrets_dir)


def _write_secret_file(path: Path, content: bytes | str) -> None:
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)
    path.chmod(0o600)


def write_all_keys(secrets_dir: Path | None = None) -> Path:
    """Generate fresh random Ed25519 keypairs and static YAML key manifests (`0600`)."""
    target = secrets_dir or get_secrets_dir()
    target.mkdir(parents=True, exist_ok=True)
    for name in KEY_NAMES:
        priv_pem, pub_pem = generate_ed25519_keypair_pem()
        _write_secret_file(target / f"{name}.ed25519", priv_pem)
        _write_secret_file(target / f"{name}.ed25519.pub", pub_pem)

    customer_hmac_key = f"chmac_{secrets.token_urlsafe(32)}"
    otp_hmac_key = f"ohmac_{secrets.token_urlsafe(32)}"
    _write_secret_file(target / "customer_hmac.key", f"{customer_hmac_key}\n")
    _write_secret_file(target / "otp_hmac.key", f"{otp_hmac_key}\n")

    service_keys = {svc: f"svc_{svc}_{secrets.token_urlsafe(32)}" for svc in SERVICE_NAMES}
    agent_keys = {
        agent: {
            "key": f"agent_{agent}_{secrets.token_urlsafe(32)}",
            "scopes": list(scopes),
        }
        for agent, scopes in AGENT_SCOPES.items()
    }
    model_keys = {
        agent: f"model_{agent}_{secrets.token_urlsafe(32)}" for agent in MODEL_AGENT_NAMES
    }
    egress_keys = {name: f"egress_{name}_{secrets.token_urlsafe(32)}" for name in EGRESS_KEY_NAMES}

    _write_secret_file(
        target / "service_keys.yaml",
        yaml.safe_dump({"service_keys": service_keys}, sort_keys=True),
    )
    _write_secret_file(
        target / "agent_keys.yaml",
        yaml.safe_dump({"agent_keys": agent_keys}, sort_keys=True),
    )
    _write_secret_file(
        target / "model_keys.yaml",
        yaml.safe_dump({"model_keys": model_keys}, sort_keys=True),
    )
    _write_secret_file(
        target / "egress_keys.yaml",
        yaml.safe_dump({"egress_keys": egress_keys}, sort_keys=True),
    )

    services_dir = target / "services"
    services_dir.mkdir(parents=True, exist_ok=True)
    for svc in SERVICE_NAMES:
        bundle: dict[str, Any] = {"service_key": service_keys[svc]}
        if svc in agent_keys:
            bundle["agent_key"] = agent_keys[svc]
        if svc in model_keys:
            bundle["model_key"] = model_keys[svc]
        if svc in egress_keys:
            bundle["egress_key"] = egress_keys[svc]
        if svc in {"records", "auditor"}:
            bundle["customer_hmac_key"] = customer_hmac_key
        if svc == "control_plane":
            bundle["otp_hmac_key"] = otp_hmac_key
        if svc == "egress":
            bundle["card_vendor_credential"] = egress_keys["card_vendor_credential"]
            bundle["phone_simulator_credential"] = egress_keys["phone_simulator_credential"]
        if svc in SPECIALIST_SERVICE_NAMES:
            bundle["allowed_caller_key_hashes"] = {
                "orchestrator": hash_key_material(str(agent_keys["orchestrator"]["key"]))
            }
        elif svc == "orchestrator":
            bundle["allowed_caller_key_hashes"] = {
                "channel": hash_key_material(service_keys["channel"])
            }
        _write_secret_file(
            services_dir / f"{svc}.yaml",
            yaml.safe_dump(bundle, sort_keys=True),
        )
    _write_secret_file(
        services_dir / "card_vendor.yaml",
        yaml.safe_dump(
            {"card_vendor_credential": egress_keys["card_vendor_credential"]},
            sort_keys=True,
        ),
    )
    _write_secret_file(
        services_dir / "phone_simulator.yaml",
        yaml.safe_dump(
            {"phone_simulator_credential": egress_keys["phone_simulator_credential"]},
            sort_keys=True,
        ),
    )
    return target
