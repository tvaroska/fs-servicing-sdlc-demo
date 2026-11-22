"""`UspsVerifier` routed exclusively through `bank.egress` (`EgressClient`, Build Plan §5.1)."""

from __future__ import annotations

import httpx

from bank.common.address import (
    DEFAULT_FIXTURE_PATH as DEFAULT_FIXTURE_PATH,
)
from bank.common.address import (
    USPS_BASE_URL as USPS_BASE_URL,
)
from bank.common.address import (
    AddressCheckResult as AddressCheckResult,
)
from bank.common.address import (
    AddressVerifier as AddressVerifier,
)
from bank.common.address import (
    FixtureVerifier as FixtureVerifier,
)
from bank.common.clients import EgressClient, ServiceClientError
from bank.common.ids import new_vendor_call_id


class UspsVerifier:
    """USPS Addresses v3 verifier routed exclusively through `bank.egress` (`EgressClient`)."""

    def __init__(
        self,
        *,
        egress_client: EgressClient | None = None,
        egress_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._egress_client: EgressClient = EgressClient.coerce(
            egress_client or http_client,
            base_url=egress_url,
            caller_agent="address_change",
        )

    async def aclose(self) -> None:
        await self._egress_client.aclose()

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
            data = await self._egress_client.lookup_usps_address(
                params=params,
                request_id=request_id,
                conversation_id=conversation_id,
                caller_agent="address_change",
            )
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
