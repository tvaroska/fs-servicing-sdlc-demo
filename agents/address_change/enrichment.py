"""Address enrichment via USPS Address Validation API (v3).

Validates and standardizes addresses using the USPS REST API with OAuth2
authentication. Returns enriched address components with confidence scores
and a human-readable list of changes.
"""

import logging
import time

import httpx

from agents.common.config import (
    ENRICHMENT_CONFIDENCE_THRESHOLD,
    USPS_BASE_URL,
    USPS_CLIENT_ID,
    USPS_CLIENT_SECRET,
)

logger = logging.getLogger(__name__)

# DPV Confirmation → confidence score
_DPV_CONFIDENCE = {
    "Y": 0.98,  # Confirmed deliverable
    "D": 0.85,  # Primary confirmed, secondary address missing
    "S": 0.75,  # Primary confirmed, secondary not confirmed
    "N": 0.40,  # Not confirmed
}
_DEFAULT_CONFIDENCE = 0.30

# Token cache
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
    data = resp.json()
    _token = data["access_token"]
    # Refresh 60 seconds before expiry
    _token_expires_at = time.monotonic() + data.get("expires_in", 3600) - 60
    return _token


async def enrich_address(
    street: str, city: str, state: str, zip_code: str
) -> dict:
    """Validate and enrich an address via USPS.

    Returns:
        {"enriched": True, "suggested": {...}, "confidence": float, "changes": [...]}
        or {"enriched": False, "reason": "..."}
    """
    if not street or not street.strip():
        return {"enriched": False, "reason": "Street address is required for USPS lookup"}

    async with httpx.AsyncClient() as client:
        try:
            token = await _get_token(client)
        except httpx.HTTPError as e:
            logger.warning("USPS OAuth failed: %s", e)
            return {"enriched": False, "reason": f"USPS authentication failed: {e}"}

        params = {"streetAddress": street.strip()}
        if city and city.strip():
            params["city"] = city.strip()
        if state and state.strip():
            params["state"] = state.strip()
        if zip_code and zip_code.strip():
            params["ZIPCode"] = zip_code.strip()

        try:
            resp = await client.get(
                f"{USPS_BASE_URL}/addresses/v3/address",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError as e:
            logger.warning("USPS address lookup failed: %s", e)
            return {"enriched": False, "reason": f"USPS lookup failed: {e}"}

    # Parse USPS response
    address = data.get("address", {})
    additional = data.get("additionalInfo", {})

    if not address:
        return {"enriched": False, "reason": "USPS returned no address match"}

    suggested = {
        "street": address.get("streetAddress", street).strip(),
        "city": address.get("city", city).strip(),
        "state": address.get("state", state).strip(),
        "zip_code": address.get("ZIPCode", zip_code).strip(),
    }

    # Confidence from DPV confirmation
    dpv = additional.get("DPVConfirmation", "")
    confidence = _DPV_CONFIDENCE.get(dpv, _DEFAULT_CONFIDENCE)

    # Below threshold → don't suggest, ask customer instead
    if confidence < ENRICHMENT_CONFIDENCE_THRESHOLD:
        return {
            "enriched": False,
            "reason": f"USPS confidence too low ({confidence:.2f}). Please provide a complete address.",
        }

    # Build change list
    original = {"street": street, "city": city, "state": state, "zip_code": zip_code}
    changes = []
    for field, new_val in suggested.items():
        old_val = original[field]
        if not old_val and new_val:
            changes.append(f"Added {field}: {new_val}")
        elif old_val and new_val and old_val.strip().lower() != new_val.strip().lower():
            changes.append(f"Corrected {field}: '{old_val}' -> '{new_val}'")

    return {
        "enriched": bool(changes),
        "suggested": suggested,
        "confidence": confidence,
        "changes": changes,
    }
