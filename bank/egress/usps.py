"""USPS v3 address verification proxy (`https://apis.usps.com`, Build Plan §3.7 & C1)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from bank.common.ids import new_vendor_call_id
from bank.egress.rules import EgressViolationError
from specialists.address_change.address_check import USPS_BASE_URL, FixtureVerifier


def validate_usps_query_params(
    params: Mapping[str, str],
    *,
    source_agent: str = "address_change",
) -> tuple[dict[str, str], list[str]]:
    """Enforce USPS v3 parameter rules: `streetAddress` and `((city and state) or ZIPCode)`."""
    street = (params.get("streetAddress") or params.get("street") or "").strip()
    secondary = (params.get("secondaryAddress") or params.get("unit") or "").strip()
    city = (params.get("city") or "").strip()
    state = (params.get("state") or "").strip()
    zip_code = (params.get("ZIPCode") or params.get("zip_code") or "").strip()

    if not street:
        raise EgressViolationError(
            "invalid_usps_params",
            "USPS lookup requires 'streetAddress'",
            source_agent=source_agent,
            destination="usps:address",
        )

    has_city_state = bool(city and state)
    has_zip = bool(zip_code)
    if not (has_city_state or has_zip):
        raise EgressViolationError(
            "invalid_usps_params",
            "USPS lookup requires both (city and state) or ZIPCode",
            source_agent=source_agent,
            destination="usps:address",
        )

    clean_query: dict[str, str] = {"streetAddress": street}
    if secondary:
        clean_query["secondaryAddress"] = secondary
    if city:
        clean_query["city"] = city
    if state:
        clean_query["state"] = state
    if zip_code:
        clean_query["ZIPCode"] = zip_code

    return clean_query, sorted(clean_query.keys())


async def forward_usps_address_lookup(
    clean_query: Mapping[str, str],
    *,
    usps_client: httpx.AsyncClient | None = None,
    use_fixture_fallback: bool = True,
) -> tuple[dict[str, Any], int, str]:
    """Forward the validated query to `https://apis.usps.com/addresses/v3/address` or fixture."""
    vendor_call_id = new_vendor_call_id()
    if usps_client is not None:
        resp = await usps_client.get(
            f"{USPS_BASE_URL}/addresses/v3/address",
            params=dict(clean_query),
        )
        body = resp.json() if resp.status_code == 200 else {"error": resp.text}
        return body, resp.status_code, vendor_call_id

    if use_fixture_fallback:
        fixture = FixtureVerifier()
        secondary = clean_query.get("secondaryAddress", "")
        res = await fixture.verify(
            street=clean_query.get("streetAddress", ""),
            city=clean_query.get("city", ""),
            state=clean_query.get("state", ""),
            zip_code=clean_query.get("ZIPCode", ""),
        )
        return (
            {
                "address": {
                    "streetAddress": res.street,
                    "secondaryAddress": secondary,
                    "city": res.city,
                    "state": res.state,
                    "ZIPCode": res.zip_code,
                },
                "additionalInfo": {
                    "DPVConfirmation": "Y" if res.valid else "N",
                },
                "valid": res.valid,
                "corrected": res.corrected,
            },
            200 if res.valid else 422,
            vendor_call_id,
        )

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{USPS_BASE_URL}/addresses/v3/address",
            params=dict(clean_query),
        )
        body = resp.json() if resp.status_code == 200 else {"error": resp.text}
        return body, resp.status_code, vendor_call_id
