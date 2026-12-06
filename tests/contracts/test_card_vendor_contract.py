"""Cross-language contract test between the TypeScript `vendor/card_services` and Python `bank`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from a2a.types import AgentSkill
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from bank.common.keys import load_egress_keys, load_private_key_pem, load_public_key_pem
from bank.common.servicing import (
    SkillExtensionSpec,
    agent_card_to_dict,
    build_servicing_agent_card,
    extract_servicing_extension,
    sign_agent_card,
    verify_agent_card_signature,
)
from bank.common.store import InMemoryBackend
from bank.control_plane.catalog import upload_vendor_card
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VENDOR_DIR = REPO_ROOT / "vendor" / "card_services"
TSX_CLI = VENDOR_DIR / "node_modules" / "tsx" / "dist" / "cli.mjs"


def build_python_signed_vendor_card(
    version: str = "1",
    *,
    url: str = "http://localhost:8401",
) -> dict[str, Any]:
    """Build and sign a `card_services` AgentCard in Python without requiring Node.js."""
    is_v2 = version in {"2", "2.0.0"}
    semver = "2.0.0" if is_v2 else "1.0.0"
    skills = [
        AgentSkill(
            id="freeze_card",
            name="Freeze Card",
            description="Freeze an active debit or credit card immediately.",
            tags=["card", "security"],
        )
    ]
    skill_specs: dict[str, SkillExtensionSpec] = {
        "freeze_card": SkillExtensionSpec(
            input_schema={
                "type": "object",
                "properties": {
                    "card_token": {
                        "type": "string",
                        "description": "Tokenized card identifier",
                    }
                },
                "required": ["card_token"],
            },
            data_scope=["card_token"],
            modes=["prepare", "execute"],
        )
    }
    if is_v2:
        skills.append(
            AgentSkill(
                id="replace_card",
                name="Replace Card",
                description="Freeze card and ship a replacement to the customer mailing address.",
                tags=["card", "replacement"],
            )
        )
        skill_specs["replace_card"] = SkillExtensionSpec(
            input_schema={
                "type": "object",
                "properties": {
                    "card_token": {
                        "type": "string",
                        "description": "Tokenized card identifier",
                    },
                    "mailing_address": {
                        "type": "string",
                        "description": "Customer mailing address for card delivery",
                    },
                },
                "required": ["card_token", "mailing_address"],
            },
            data_scope=["card_token", "mailing_address"],
            modes=["prepare", "execute"],
        )
    unsigned = build_servicing_agent_card(
        name="card_services",
        description="External card processor",
        url=url,
        version=semver,
        display_name="Card Services Vendor",
        owner="External Card Processor Inc.",
        risk_tier="low",
        skills=skills,
        skill_specs=skill_specs,
    )
    signed = sign_agent_card(unsigned, load_private_key_pem("card_vendor"), kid="card-vendor-v1")
    return agent_card_to_dict(signed)


def create_recorded_card_vendor_app(
    *,
    expected_credential: str | None = None,
    version: str = "1.0.0",
) -> tuple[FastAPI, dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Create an in-process ASGI mirror of `vendor/card_services` for scenario tests."""
    app = FastAPI(title="Recorded Card Services Vendor Mirror")
    cards: dict[str, dict[str, Any]] = {
        "tok_cc_4821": {
            "card_token": "tok_cc_4821",
            "last4": "4821",
            "card_type": "credit",
            "status": "active",
            "updated_at": "2026-03-01T00:00:00Z",
        },
        "tok_deb_1001": {
            "card_token": "tok_deb_1001",
            "last4": "1001",
            "card_type": "debit",
            "status": "active",
            "updated_at": "2026-03-01T00:00:00Z",
        },
    }
    calls: list[dict[str, Any]] = []

    def _check_auth(authorization: str | None) -> bool:
        expected = expected_credential or load_egress_keys().get("card_vendor_credential", "")
        return authorization == f"Bearer {expected}"

    @app.get("/reconciliation")
    async def get_reconciliation(
        authorization: str | None = Header(default=None),
    ) -> Any:
        if not _check_auth(authorization):
            return JSONResponse(status_code=403, content={"error": "invalid_vendor_credential"})
        return {
            "vendor": "card_services",
            "cards": list(cards.values()),
            "calls": list(calls),
        }

    @app.post("/")
    async def post_a2a(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        if not _check_auth(authorization):
            return JSONResponse(status_code=403, content={"error": "invalid_vendor_credential"})
        body = await request.json()
        rpc_id = body.get("id", "1")
        params = body.get("params") or {}
        meta = params.get("metadata") or {}
        message = params.get("message") or {}
        msg_meta = message.get("metadata") or {}
        vendor_call_id = str(
            meta.get("vendor.call_id") or msg_meta.get("vendor.call_id") or "vcall_unknown"
        )
        parts = message.get("parts") or []
        data_part = (parts[0].get("data") or {}) if parts else {}
        mode = str(data_part.get("mode") or "prepare")
        skill = str(data_part.get("skill") or "freeze_card")
        values = dict(data_part.get("values") or {})
        card_token = str(values.get("card_token") or "")

        allowed = ["freeze_card", "replace_card"] if version.startswith("2") else ["freeze_card"]
        if skill not in allowed or card_token not in cards:
            service_result: dict[str, Any] = {
                "status": "refused",
                "code": "card_not_found" if skill in allowed else "unsupported_skill",
                "errors": ["Vendor refused card operation"],
            }
        elif mode == "prepare":
            card_rec = cards[card_token]
            calls.append(
                {
                    "vendor_call_id": vendor_call_id,
                    "skill": skill,
                    "mode": "prepare",
                    "card_token": card_token,
                    "status": card_rec["status"],
                    "at": "2026-03-15T12:00:00Z",
                }
            )
            service_result = {
                "status": "ready",
                "values": values,
                "facts": {
                    "card_type": card_rec["card_type"],
                    "last4": card_rec["last4"],
                    "current_status": card_rec["status"],
                },
                "display": {"summary": f"{skill} for card ending {card_rec['last4']}"},
            }
        else:
            card_rec = cards[card_token]
            prev_status = card_rec["status"]
            new_status = "replaced" if skill == "replace_card" else "frozen"
            card_rec["status"] = new_status
            card_rec["updated_at"] = "2026-03-15T12:00:01Z"
            rcpt_id = f"rcpt_v_{vendor_call_id.removeprefix('vcall_')}"
            calls.append(
                {
                    "vendor_call_id": vendor_call_id,
                    "skill": skill,
                    "mode": "execute",
                    "card_token": card_token,
                    "status": new_status,
                    "receipt_id": rcpt_id,
                    "at": "2026-03-15T12:00:01Z",
                }
            )
            after_state: dict[str, Any] = {"card_token": card_token, "status": new_status}
            if skill == "replace_card" and "mailing_address" in values:
                after_state["mailing_address"] = values["mailing_address"]
            service_result = {
                "status": "completed",
                "values": values,
                "receipt": {
                    "receipt_id": rcpt_id,
                    "action": skill,
                    "customer_id": "vendor_tokenized",
                    "before": {"card_token": card_token, "status": prev_status},
                    "after": after_state,
                    "at": "2026-03-15T12:00:01Z",
                    "vendor_call_id": vendor_call_id,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "id": f"task_{vendor_call_id}",
                "contextId": f"ctx_{vendor_call_id}",
                "status": {
                    "state": (
                        "TASK_STATE_FAILED"
                        if service_result["status"] == "refused"
                        else "TASK_STATE_COMPLETED"
                    )
                },
                "artifacts": [
                    {
                        "artifactId": f"art_{vendor_call_id}",
                        "name": "service_result",
                        "parts": [{"data": service_result}],
                    }
                ],
            },
        }

    return app, cards, calls


def generate_ts_signed_vendor_card(version: str = "1") -> dict[str, Any]:
    """Invoke the TypeScript `src/card.ts` generator using `node` on PATH."""
    node_bin = shutil.which("node")
    if node_bin is None or not TSX_CLI.is_file():
        msg = (
            "node or vendor/card_services/node_modules missing; run npm ci in vendor/card_services"
        )
        raise RuntimeError(msg)
    env = dict(os.environ)
    res = subprocess.run(
        [node_bin, str(TSX_CLI), str(VENDOR_DIR / "src" / "card.ts"), version],
        cwd=str(VENDOR_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    data: dict[str, Any] = json.loads(res.stdout)
    return data


async def test_python_signed_v1_and_v2_cards_verify_and_upload() -> None:
    pub_pem = load_public_key_pem("card_vendor")

    v1_card = build_python_signed_vendor_card("1")
    assert v1_card["version"] == "1.0.0"
    assert verify_agent_card_signature(v1_card, pub_pem) is True
    v1_ext = extract_servicing_extension(v1_card)
    assert list(v1_ext.skills.keys()) == ["freeze_card"]
    assert v1_ext.skills["freeze_card"].data_scope == ["card_token"]

    # Tampered or unsigned Python AgentCards must fail signature verification
    tampered_v1 = {**v1_card, "version": "9.9.9"}
    assert verify_agent_card_signature(tampered_v1, pub_pem) is False
    unsigned_v1 = {k: v for k, v in v1_card.items() if k != "signatures"}
    assert verify_agent_card_signature(unsigned_v1, pub_pem) is False

    # Recorded card vendor mirror fails closed on bad auth, unsupported skill, and missing token
    from tests.conftest import a2a_send_rpc, asgi_client

    mirror_app, _, mirror_calls = create_recorded_card_vendor_app(version="1.0.0")
    async with asgi_client(mirror_app, "http://card-mirror") as mirror_client:
        bad_auth = await mirror_client.post(
            "/",
            headers={"Authorization": "Bearer wrong-credential"},
            json=a2a_send_rpc({"mode": "prepare", "skill": "freeze_card", "values": {}}),
        )
        assert bad_auth.status_code == 403

        cred = load_egress_keys()["card_vendor_credential"]
        bad_skill = await mirror_client.post(
            "/",
            headers={"Authorization": f"Bearer {cred}"},
            json=a2a_send_rpc(
                {
                    "mode": "execute",
                    "skill": "replace_card",
                    "values": {"card_token": "tok_cc_4821", "mailing_address": "1 Elm St"},
                }
            ),
        )
        assert bad_skill.status_code == 200
        assert (
            bad_skill.json()["result"]["artifacts"][0]["parts"][0]["data"]["code"]
            == "unsupported_skill"
        )
        bad_card = await mirror_client.post(
            "/",
            headers={"Authorization": f"Bearer {cred}"},
            json=a2a_send_rpc(
                {
                    "mode": "prepare",
                    "skill": "freeze_card",
                    "values": {"card_token": "tok_unknown_9999"},
                }
            ),
        )
        assert bad_card.status_code == 200
        assert (
            bad_card.json()["result"]["artifacts"][0]["parts"][0]["data"]["code"]
            == "card_not_found"
        )
        assert mirror_calls == []

    v2_card = build_python_signed_vendor_card("2")
    assert v2_card["version"] == "2.0.0"
    assert verify_agent_card_signature(v2_card, pub_pem) is True
    v2_ext = extract_servicing_extension(v2_card)
    assert sorted(v2_ext.skills.keys()) == ["freeze_card", "replace_card"]
    assert v2_ext.skills["replace_card"].data_scope == ["card_token", "mailing_address"]


async def test_typescript_signed_v1_and_v2_cards_verify_in_python() -> None:
    if shutil.which("node") is None:
        pytest.skip("Skipping TypeScript card vendor contract check: node binary not found on PATH")
    if not TSX_CLI.is_file():
        pytest.skip(
            "Skipping TypeScript card vendor contract check: "
            "vendor/card_services/node_modules missing (run npm ci in vendor/card_services)"
        )
    pub_pem = load_public_key_pem("card_vendor")

    v1_card = generate_ts_signed_vendor_card("1")
    assert v1_card["version"] == "1.0.0"
    assert verify_agent_card_signature(v1_card, pub_pem) is True
    v1_ext = extract_servicing_extension(v1_card)
    assert list(v1_ext.skills.keys()) == ["freeze_card"]
    assert v1_ext.skills["freeze_card"].data_scope == ["card_token"]

    v2_card = generate_ts_signed_vendor_card("2")
    assert v2_card["version"] == "2.0.0"
    assert verify_agent_card_signature(v2_card, pub_pem) is True
    v2_ext = extract_servicing_extension(v2_card)
    assert sorted(v2_ext.skills.keys()) == ["freeze_card", "replace_card"]
    assert v2_ext.skills["replace_card"].data_scope == ["card_token", "mailing_address"]

    # Also verify control-plane upload accepts both TypeScript-signed cards
    import httpx

    from tests.conftest import make_asgi_cp_client

    rec_store = RecordsStore(backend=InMemoryBackend(RECORDS_METADATA))
    await rec_store.initialize()
    _, cp_client_tmp = await make_asgi_cp_client()
    rec_app = create_records_app(store=rec_store, control_plane_client=cp_client_tmp)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        cp_store = ControlPlaneStore(
            backend=InMemoryBackend(CONTROL_PLANE_METADATA),
            records_client=rec_client,
        )
        await cp_store.initialize()
        entry_v1 = await upload_vendor_card(
            cp_store, card=v1_card, staff_id="dana", request_id="req_ts_v1"
        )
        assert entry_v1["status"] == "pending"
        assert entry_v1["card"]["version"] == "1.0.0"

        entry_v2 = await upload_vendor_card(
            cp_store, card=v2_card, staff_id="dana", request_id="req_ts_v2"
        )
        assert entry_v2["status"] == "pending"
        assert entry_v2["card"]["version"] == "2.0.0"

        # Tampered or stripped TypeScript-signed cards must fail Control Plane upload
        tampered_ts_v2 = {**v2_card, "description": "Tampered external processor"}
        assert verify_agent_card_signature(tampered_ts_v2, pub_pem) is False
        with pytest.raises(ValueError, match="signature"):
            await upload_vendor_card(
                cp_store, card=tampered_ts_v2, staff_id="dana", request_id="req_ts_tampered"
            )
        unsigned_ts_v1 = {k: v for k, v in v1_card.items() if k != "signatures"}
        with pytest.raises(ValueError, match="signature"):
            await upload_vendor_card(
                cp_store, card=unsigned_ts_v1, staff_id="dana", request_id="req_ts_unsigned"
            )
        await cp_store.close()
    await rec_store.close()
