"""Shared address verification contract and offline fixture verifier."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Protocol

import yaml
from pydantic import BaseModel, Field

from bank.common.keys import REPO_ROOT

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
