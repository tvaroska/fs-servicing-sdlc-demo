"""External SMS phone simulator (`:8402`) outside the Springfield Savings perimeter.

Receives one-time verification codes exclusively from `bank.egress` using its
carrier credential (`phone_simulator_credential`) and serves `"John's phone"`
with an independent device PIN login (`phone_device_session`), ensuring a
compromised bank web session (`fs_identity`) cannot read step-up codes.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
import yaml
from fastapi import Cookie, FastAPI, Header, HTTPException, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

PHONE_COOKIE_NAME = "phone_device_session"
INDEX_HTML_PATH = Path(__file__).resolve().parent / "index.html"

DEFAULT_DEVICES: dict[str, dict[str, str]] = {
    "555-0101": {"pin": "0101", "label": "John's phone"},
    "555-0102": {"pin": "0102", "label": "Maria's phone"},
    "555-0103": {"pin": "0103", "label": "Bob's phone"},
}


class SmsDeliveryRequest(BaseModel):
    phone: str
    body: str
    vendor_call_id: str = ""


class DeviceLoginRequest(BaseModel):
    phone: str
    pin: str


def _resolve_secrets_dir(secrets_dir: Path | None = None) -> Path:
    if secrets_dir is not None:
        return secrets_dir
    override = os.getenv("FS_SECRETS_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "secrets"


def _load_carrier_credential(secrets_dir: Path | None = None) -> str:
    base = _resolve_secrets_dir(secrets_dir)
    scoped = base / "services" / "phone_simulator.yaml"
    if scoped.is_file():
        raw = yaml.safe_load(scoped.read_text(encoding="utf-8")) or {}
        cred = str(raw.get("phone_simulator_credential") or "").strip()
        if cred:
            return cred
    egress_file = base / "egress_keys.yaml"
    if egress_file.is_file():
        raw = yaml.safe_load(egress_file.read_text(encoding="utf-8")) or {}
        mapping = raw.get("egress_keys") or {}
        cred = str(mapping.get("phone_simulator_credential") or "").strip()
        if cred:
            return cred
    msg = f"Missing phone_simulator_credential in {base}"
    raise RuntimeError(msg)


def create_phone_simulator_app(
    *,
    secrets_dir: Path | None = None,
    devices: dict[str, dict[str, str]] | None = None,
) -> FastAPI:
    """Create the external Phone Simulator FastAPI application (`:8402`)."""
    device_directory = dict(devices or DEFAULT_DEVICES)
    device_hmac_secret = secrets.token_bytes(32)
    inbox_by_phone: dict[str, list[dict[str, Any]]] = {}
    seq_counter = {"next": 1}

    def _sign_device_session(phone: str) -> str:
        nonce = secrets.token_urlsafe(12)
        payload = f"{phone}:{nonce}"
        sig = hmac.new(device_hmac_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}:{sig}"

    def _verify_device_session(cookie_val: str | None) -> str:
        if not cookie_val:
            raise HTTPException(status_code=401, detail="Phone device is locked")
        parts = cookie_val.split(":")
        if len(parts) != 3:
            raise HTTPException(status_code=401, detail="Invalid device session")
        phone, nonce, sig = parts
        payload = f"{phone}:{nonce}"
        expected = hmac.new(device_hmac_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not secrets.compare_digest(sig, expected) or phone not in device_directory:
            raise HTTPException(status_code=401, detail="Invalid device session")
        return phone

    app = FastAPI(title="Carrier SMS Phone Simulator", version="1.0.0")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy", "service": "phone_simulator"}

    @app.get("/", response_class=HTMLResponse)
    async def get_phone_page() -> HTMLResponse:
        return HTMLResponse(INDEX_HTML_PATH.read_text(encoding="utf-8"))

    @app.post("/sms")
    async def post_sms(
        req: SmsDeliveryRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        expected_cred = _load_carrier_credential(secrets_dir)
        token = (authorization or "").removeprefix("Bearer ").strip()
        if not token or not secrets.compare_digest(token, expected_cred):
            raise HTTPException(status_code=401, detail="Invalid carrier credential")

        msg_id = seq_counter["next"]
        seq_counter["next"] += 1
        item = {
            "id": msg_id,
            "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "phone": req.phone,
            "body": req.body,
            "vendor_call_id": req.vendor_call_id,
        }
        inbox_by_phone.setdefault(req.phone, []).append(item)
        return {"delivered": True, "message_id": msg_id}

    @app.post("/device/login")
    async def post_device_login(
        req: DeviceLoginRequest,
        response: Response,
    ) -> dict[str, Any]:
        phone = req.phone.strip()
        entry = device_directory.get(phone)
        if entry is None or not secrets.compare_digest(req.pin.strip(), entry["pin"]):
            raise HTTPException(status_code=401, detail="Invalid phone number or device PIN")
        session_val = _sign_device_session(phone)
        response.set_cookie(
            key=PHONE_COOKIE_NAME,
            value=session_val,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=900,
        )
        return {
            "authenticated": True,
            "phone": phone,
            "device_label": entry["label"],
        }

    @app.post("/device/logout")
    async def post_device_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(key=PHONE_COOKIE_NAME, path="/")
        return {"authenticated": False}

    @app.get("/device/messages")
    async def get_device_messages(
        device_cookie: str | None = Cookie(default=None, alias=PHONE_COOKIE_NAME),
    ) -> dict[str, Any]:
        phone = _verify_device_session(device_cookie)
        entry = device_directory[phone]
        return {
            "authenticated": True,
            "phone": phone,
            "device_label": entry["label"],
            "messages": list(inbox_by_phone.get(phone, [])),
        }

    return app


def main() -> None:
    port = int(os.getenv("PORT", "8402"))
    uvicorn.run(create_phone_simulator_app(), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
