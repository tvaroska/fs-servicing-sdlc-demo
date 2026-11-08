"""Address enrichment via USPS Address Validation API (v3).

Validates and standardizes addresses using the USPS REST API with OAuth2
authentication. Returns enriched address components with confidence scores
and a human-readable list of changes.
"""

import logging
import time
from typing import Any

import httpx

from agents.common.config import (
    ENRICHMENT_CONFIDENCE_THRESHOLD,
    USPS_BASE_URL,
    USPS_CLIENT_ID,
    USPS_CLIENT_SECRET,
)

logger = logging.getLogger(__name__)

_DPV_CONFIDENCE = {
    "Y": 0.98,
    "D": 0.85,
    "S": 0.75,
    "N": 0.40,
}
_DEFAULT_CONFIDENCE = 0.30

_token: str = ""
_token_expires_at: float = 0.0


async def _get_token(client: httpx.AsyncClient) -> str:
    """Get a USPS OAuth2 bearer token, refreshing if expired."""
    global _token, _token_expires_at

    if _token and time.monotonic() < _token_expires_at:
        return _token

    resp = await client.post(
        f"{USPS_BASE_URL}/oauth2/v3/token",
        data={
            "grant_type": "client_credentials",
            "client_id": USPS_CLIENT_ID,
            "client_secret": USPS_CLIENT_SECRET,
        },
    )
    resp.raise_for_status()
    data: dict[str, Any] = resp.json()
    _token = str(data["access_token"])
    _token_expires_at = time.monotonic() + float(data.get("expires_in", 3600)) - 60
    return _token


async def enrich_address(
    street: str,
    city: str,
    state: str,
    zip_code: str,
) -> dict[str, Any]:
    """Validate and enrich an address via USPS."""
    if not isinstance(street, str) or not street.strip():
        return {
            "enriched": False,
            "reason": "Street address is required for USPS lookup",
        }

    city_clean = city.strip() if isinstance(city, str) else ""
    state_clean = state.strip() if isinstance(state, str) else ""
    zip_clean = zip_code.strip() if isinstance(zip_code, str) else ""

    if not ((city_clean and state_clean) or zip_clean):
        return {
            "enriched": False,
            "reason": "USPS lookup requires either city and state or a 5-digit ZIP code",
        }

    async with httpx.AsyncClient() as client:
        try:
            token = await _get_token(client)
        except httpx.HTTPError as exc:
            logger.warning("USPS OAuth failed: %s", exc)
            return {
                "enriched": False,
                "reason": f"USPS authentication failed: {exc}",
            }

        params: dict[str, str] = {"streetAddress": street.strip()}
        if city_clean:
            params["city"] = city_clean
        if state_clean:
            params["state"] = state_clean
        if zip_clean:
            params["ZIPCode"] = zip_clean

        try:
            resp = await client.get(
                f"{USPS_BASE_URL}/addresses/v3/address",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
        except httpx.HTTPError as exc:
            logger.warning("USPS address lookup failed: %s", exc)
            return {"enriched": False, "reason": f"USPS lookup failed: {exc}"}

    address: dict[str, Any] = data.get("address", {})
    additional: dict[str, Any] = data.get("additionalInfo", {})

    if not address:
        return {"enriched": False, "reason": "USPS returned no address match"}

    suggested = {
        "street": str(address.get("streetAddress", street)).strip(),
        "city": str(address.get("city", city_clean)).strip(),
        "state": str(address.get("state", state_clean)).strip(),
        "zip_code": str(address.get("ZIPCode", zip_clean)).strip(),
    }

    dpv = str(additional.get("DPVConfirmation", ""))
    confidence = _DPV_CONFIDENCE.get(dpv, _DEFAULT_CONFIDENCE)

    if confidence < ENRICHMENT_CONFIDENCE_THRESHOLD:
        return {
            "enriched": False,
            "reason": (
                f"USPS confidence too low ({confidence:.2f}). "
                "Please provide a complete address."
            ),
        }

    original = {
        "street": street,
        "city": city_clean,
        "state": state_clean,
        "zip_code": zip_clean,
    }
    changes: list[str] = []
    for field, new_val in suggested.items():
        old_val = original[field]
        if not old_val and new_val:
            changes.append(f"Added {field}: {new_val}")
        elif (
            old_val
            and new_val
            and old_val.strip().lower() != new_val.strip().lower()
        ):
            changes.append(f"Corrected {field}: '{old_val}' -> '{new_val}'")

    return {
        "enriched": bool(changes),
        "suggested": suggested,
        "confidence": confidence,
        "changes": changes,
    }
