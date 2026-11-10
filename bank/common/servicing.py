"""Servicing Protocol v1 (`prepare -> approve -> execute`) and Agent Card extension (§2.4-2.5)."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any, Literal

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentCardSignature,
    AgentExtension,
    AgentInterface,
    AgentSkill,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, TransportProtocol
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from google.protobuf import json_format, struct_pb2
from pydantic import BaseModel, Field

from bank.common.canonical import canonical_json

SERVICING_EXTENSION_URI = "https://github.com/tvaroska/fs-servicing/ext/servicing/v1"

ServicingMode = Literal["prepare", "execute"]
RiskTier = Literal["low", "medium", "high"]


def _default_servicing_modes() -> list[ServicingMode]:
    return ["prepare", "execute"]


class ServicingPayload(BaseModel):
    """Inbound A2A DataPart payload sent to a servicing specialist."""

    mode: ServicingMode
    skill: str
    values: dict[str, Any] = Field(default_factory=dict)


class ReceiptModel(BaseModel):
    """Core banking execution receipt (`Build Plan §2.6`)."""

    receipt_id: str
    action: str
    customer_id: str
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    at: str
    approval_jti: str | None = None


class ServiceResult(BaseModel):
    """Standard outbound A2A DataPart artifact returned by every specialist."""

    status: Literal["ready", "completed", "refused", "input_required"]
    values: dict[str, Any] | None = None
    facts: dict[str, Any] | None = None
    display: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    code: str | None = None
    errors: list[str] = Field(default_factory=list)
    question: str | None = None


class SkillExtensionSpec(BaseModel):
    """Per-skill schema, personal-data scope, and modes inside `ext/servicing/v1`."""

    input_schema: dict[str, Any]
    data_scope: list[str] = Field(default_factory=list)
    modes: list[ServicingMode] = Field(default_factory=_default_servicing_modes)


class ServicingExtensionParams(BaseModel):
    """Extension parameters inside `capabilities.extensions[]` for `ext/servicing/v1`."""

    display_name: str
    owner: str
    risk_tier: RiskTier
    skills: dict[str, SkillExtensionSpec]


def agent_card_to_dict(card: AgentCard | Mapping[str, Any]) -> dict[str, Any]:
    """Serialize an `AgentCard` protobuf message or dictionary to a plain JSON-ready dict."""
    if isinstance(card, AgentCard):
        data: dict[str, Any] = json_format.MessageToDict(card, preserving_proto_field_name=True)
        return data
    return dict(card)


def dict_to_agent_card(card: AgentCard | Mapping[str, Any]) -> AgentCard:
    """Parse an `AgentCard` protobuf message from a dict or return a copy of `card`."""
    if isinstance(card, AgentCard):
        copy_card = AgentCard()
        copy_card.CopyFrom(card)
        return copy_card
    raw = dict(card)
    if "url" in raw and "supported_interfaces" not in raw and "supportedInterfaces" not in raw:
        url_val = str(raw.pop("url"))
        raw["supported_interfaces"] = [
            {
                "url": url_val,
                "protocol_binding": TransportProtocol.JSONRPC.value,
                "protocol_version": PROTOCOL_VERSION_1_0,
            }
        ]
    msg = AgentCard()
    json_format.ParseDict(raw, msg, ignore_unknown_fields=True)
    return msg


def build_servicing_agent_card(
    *,
    name: str,
    description: str,
    url: str,
    version: str,
    display_name: str,
    owner: str,
    risk_tier: RiskTier,
    skills: list[AgentSkill],
    skill_specs: dict[str, SkillExtensionSpec],
) -> AgentCard:
    """Build a valid A2A v1.0 `AgentCard` embedding the `ext/servicing/v1` extension."""
    ext_params = ServicingExtensionParams(
        display_name=display_name,
        owner=owner,
        risk_tier=risk_tier,
        skills=skill_specs,
    )
    params_struct = struct_pb2.Struct()
    json_format.ParseDict(ext_params.model_dump(mode="json"), params_struct)
    extension = AgentExtension(
        uri=SERVICING_EXTENSION_URI,
        description="Springfield Savings governed servicing extension v1",
        required=True,
        params=params_struct,
    )
    return AgentCard(
        name=name,
        description=description,
        version=version,
        supported_interfaces=[
            AgentInterface(
                url=url,
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version=PROTOCOL_VERSION_1_0,
            )
        ],
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json", "text/plain"],
        capabilities=AgentCapabilities(
            streaming=False,
            push_notifications=False,
            extensions=[extension],
        ),
        skills=skills,
    )


def extract_servicing_extension(card: AgentCard | Mapping[str, Any]) -> ServicingExtensionParams:
    """Extract and validate `ServicingExtensionParams` from an `AgentCard` or dict."""
    card_dict = agent_card_to_dict(card)
    capabilities = card_dict.get("capabilities") or {}
    extensions = capabilities.get("extensions") or []
    for ext in extensions:
        if isinstance(ext, Mapping) and ext.get("uri") == SERVICING_EXTENSION_URI:
            params = ext.get("params") or {}
            return ServicingExtensionParams.model_validate(params)
    msg = f"Agent card is missing required extension {SERVICING_EXTENSION_URI}"
    raise ValueError(msg)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _canonical_card_payload_bytes(card: AgentCard | Mapping[str, Any]) -> bytes:
    card_dict = agent_card_to_dict(card)
    without_sigs = {k: v for k, v in card_dict.items() if k != "signatures"}
    return canonical_json(without_sigs).encode("utf-8")


def sign_agent_card(
    card: AgentCard | Mapping[str, Any],
    private_key_pem: bytes,
    *,
    kid: str = "card-vendor-v1",
) -> AgentCard:
    """Attach an RFC 7515 flattened JWS `AgentCardSignature` over the canonical card JSON."""
    card_model = dict_to_agent_card(card)
    priv = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        msg = "Agent card signing requires an Ed25519PrivateKey"
        raise TypeError(msg)

    protected_header = {"alg": "EdDSA", "kid": kid, "typ": "JOSE"}
    protected_b64 = _b64url_encode(
        json.dumps(protected_header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_b64 = _b64url_encode(_canonical_card_payload_bytes(card_model))
    signing_input = f"{protected_b64}.{payload_b64}".encode("ascii")
    sig_b64 = _b64url_encode(priv.sign(signing_input))

    hdr_struct = struct_pb2.Struct()
    json_format.ParseDict({"kid": kid}, hdr_struct)
    sig_entry = AgentCardSignature(
        protected=protected_b64,
        signature=sig_b64,
        header=hdr_struct,
    )
    del card_model.signatures[:]
    card_model.signatures.append(sig_entry)
    return card_model


def verify_agent_card_signature(
    card: AgentCard | Mapping[str, Any],
    public_key_pem: bytes,
) -> bool:
    """Verify the first `AgentCardSignature` on `card` against `public_key_pem`."""
    try:
        card_model = dict_to_agent_card(card)
    except (ValueError, TypeError, KeyError):
        return False

    if not card_model.signatures:
        return False

    pub = serialization.load_pem_public_key(public_key_pem)
    if not isinstance(pub, Ed25519PublicKey):
        return False

    sig_entry = card_model.signatures[0]
    try:
        protected_raw = _b64url_decode(sig_entry.protected)
        protected_obj = json.loads(protected_raw.decode("utf-8"))
        if protected_obj.get("alg") != "EdDSA":
            return False
        payload_b64 = _b64url_encode(_canonical_card_payload_bytes(card_model))
        signing_input = f"{sig_entry.protected}.{payload_b64}".encode("ascii")
        sig_bytes = _b64url_decode(sig_entry.signature)
        pub.verify(sig_bytes, signing_input)
    except (InvalidSignature, ValueError, KeyError, UnicodeDecodeError):
        return False
    return True
