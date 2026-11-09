"""`AddressVerifier` protocol with `FixtureVerifier` and `UspsVerifier` (Build Plan §5.1)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Protocol

import httpx
import yaml
from pydantic import BaseModel, Field

from bank.common.clients import BaseServiceClient, EgressClient, ServiceClientError
from bank.common.ids import (
    HEADER_CONVERSATION_ID,
    HEADER_EGRESS_KEY,
    HEADER_REQUEST_ID,
    HEADER_VENDOR_CALL_ID,
    new_vendor_call_id,
)
from bank.common.keys import REPO_ROOT, load_egress_keys

USPS_BASE_URL = "https://apis.usps.com"
DEFAULT_FIXTURE_PATH = REPO_ROOT / "config" / "address_fixture.yaml"
_ZIP_RE = re.compile(r"^\d{5}(-\d{4})?$")
_STATE_RE = re.compile(r"^[A-Za-z]{2}$")


class AddressCheckResult(BaseModel):
    """Result of checking and standardizing an address."""

    valid: bool
    street: str = ""
    city: str = ""
    state: str = ""
    zip_code: str = ""
    corrected: bool = False
    changes: list[str] = Field(default_factory=list)
    reason: str | None = None
    vendor_call_id: str | None = None


class AddressVerifier(Protocol):
    """Protocol for address standardization backends (`fixture` or `usps`)."""

    async def verify(
        self,
        *,
        street: str,
        city: str = "",
        state: str = "",
        zip_code: str = "",
        request_id: str = "req_addr",
        conversation_id: str = "conv_addr",
    ) -> AddressCheckResult: ...


class FixtureVerifier:
    """Offline deterministic address verifier backed by `config/address_fixture.yaml`."""

    def __init__(self, fixture_path: Path | None = None) -> None:
        self.fixture_path = fixture_path or DEFAULT_FIXTURE_PATH
        raw = yaml.safe_load(self.fixture_path.read_text(encoding="utf-8")) or {}
        self._fixtures: list[dict[str, Any]] = list(raw.get("fixtures") or [])

    async def verify(
        self,
        *,
        street: str,
        city: str = "",
        state: str = "",
        zip_code: str = "",
        request_id: str = "req_addr",
        conversation_id: str = "conv_addr",
    ) -> AddressCheckResult:
        del request_id, conversation_id
        clean_street = street.strip()
        clean_city = city.strip()
        clean_state = state.strip().upper()
        clean_zip = zip_code.strip()

        if not clean_street:
            return AddressCheckResult(valid=False, reason="street is required")

        norm_street = re.sub(r"\s+", " ", clean_street.lower())
        for entry in self._fixtures:
            match_key = str(entry.get("input_match") or "").strip().lower()
            if match_key and (norm_street == match_key or norm_street.startswith(match_key)):
                std = entry.get("standardized") or {}
                std_street = str(std.get("street") or clean_street)
                std_city = str(std.get("city") or clean_city)
                std_state = str(std.get("state") or clean_state)
                std_zip = str(std.get("zip_code") or clean_zip)

                suffix = clean_street[len(match_key) :].strip(" ,")
                if suffix and suffix.lower() not in std_street.lower():
                    std_street = f"{std_street} {suffix}"

                changes: list[str] = list(entry.get("changes") or [])
                corrected = bool(entry.get("corrected", False))
                if clean_city and clean_city.lower() != std_city.lower():
                    corrected = True
                    msg = f"City standardized from {clean_city!r} to {std_city!r}"
                    if msg not in changes:
                        changes.append(msg)
                return AddressCheckResult(
                    valid=True,
                    street=std_street,
                    city=std_city,
                    state=std_state,
                    zip_code=std_zip,
                    corrected=corrected,
                    changes=changes,
                )

        if not ((clean_city and clean_state) or clean_zip):
            return AddressCheckResult(
                valid=False,
                reason="Either (city and state) or zip_code is required alongside street",
            )
        if clean_zip and not _ZIP_RE.match(clean_zip):
            return AddressCheckResult(
                valid=False,
                reason=f"Invalid ZIP code format: {clean_zip!r}",
            )
        if clean_state and not _STATE_RE.match(clean_state):
            return AddressCheckResult(
                valid=False,
                reason=f"Invalid two-letter state code: {clean_state!r}",
            )
        return AddressCheckResult(
            valid=True,
            street=clean_street,
            city=clean_city or "Springfield",
            state=clean_state or "IL",
            zip_code=clean_zip or "62701",
            corrected=False,
            changes=[],
        )


class _UspsHttpClient(BaseServiceClient):
    service_name = "usps"
    default_url = USPS_BASE_URL
    env_var = "USPS_BASE_URL"


class UspsVerifier:
    """USPS Addresses v3 verifier routed through `EgressClient` or pooled `_UspsHttpClient`."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        proxy_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        egress_client: EgressClient | None = None,
    ) -> None:
        self.base_url = (base_url or os.getenv("USPS_BASE_URL") or USPS_BASE_URL).rstrip("/")
        self.proxy_url = proxy_url or os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
        self._egress_client = egress_client
        self._usps_client = _UspsHttpClient(http_client=http_client, base_url=self.base_url)

    async def verify(
        self,
        *,
        street: str,
        city: str = "",
        state: str = "",
        zip_code: str = "",
        request_id: str = "req_addr",
        conversation_id: str = "conv_addr",
    ) -> AddressCheckResult:
        clean_street = street.strip()
        clean_city = city.strip()
        clean_state = state.strip().upper()
        clean_zip = zip_code.strip()

        if not clean_street:
            return AddressCheckResult(valid=False, reason="street is required")
        # C1 rule: refuse street-only lookups locally before any HTTP call
        if not ((clean_city and clean_state) or clean_zip):
            return AddressCheckResult(
                valid=False,
                reason="USPS lookup requires (city and state) or zip_code in addition to street",
            )

        vcall_id = new_vendor_call_id()
        params: dict[str, str] = {"streetAddress": clean_street}
        if clean_city:
            params["city"] = clean_city
        if clean_state:
            params["state"] = clean_state
        if clean_zip:
            params["ZIPCode"] = clean_zip[:5]

        try:
            if self._egress_client is not None:
                data = await self._egress_client.lookup_usps_address(
                    params=params,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    caller_agent="address_change",
                )
            else:
                egress_key = load_egress_keys()["address_change"]
                headers = {
                    HEADER_VENDOR_CALL_ID: vcall_id,
                    HEADER_EGRESS_KEY: egress_key,
                    HEADER_REQUEST_ID: request_id,
                    HEADER_CONVERSATION_ID: conversation_id,
                }
                resp = await self._usps_client.request_raw(
                    "GET",
                    f"{self.base_url}/addresses/v3/address",
                    params=params,
                    headers=headers,
                )
                data = resp.json()
        except ServiceClientError as exc:
            status_lbl = exc.status_code if exc.status_code is not None else "error"
            return AddressCheckResult(
                valid=False,
                reason=f"USPS lookup failed with HTTP {status_lbl}",
                vendor_call_id=vcall_id,
            )

        addr = data.get("address") or data
        std_street = str(addr.get("streetAddress") or clean_street)
        std_city = str(addr.get("city") or clean_city)
        std_state = str(addr.get("state") or clean_state)
        std_zip = str(addr.get("ZIPCode") or clean_zip)
        changes: list[str] = []
        if std_street.lower() != clean_street.lower():
            changes.append(f"Street standardized from {clean_street!r} to {std_street!r}")
        if clean_city and std_city.lower() != clean_city.lower():
            changes.append(f"City standardized from {clean_city!r} to {std_city!r}")
        return AddressCheckResult(
            valid=True,
            street=std_street,
            city=std_city,
            state=std_state,
            zip_code=std_zip,
            corrected=bool(changes),
            changes=changes,
            vendor_call_id=vcall_id,
        )
