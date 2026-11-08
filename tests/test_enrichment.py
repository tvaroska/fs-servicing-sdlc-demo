"""Tests for two-phase address enrichment via USPS API."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from agents.address_change.enrichment import enrich_address

from .conftest import a2a_request, extract_result, make_a2a_client

USPS_SUCCESS_RESPONSE = {
    "address": {
        "streetAddress": "742 EVERGREEN TER",
        "city": "SPRINGFIELD",
        "state": "IL",
        "ZIPCode": "62704",
        "ZIPPlus4": "1234",
    },
    "additionalInfo": {
        "DPVConfirmation": "Y",
        "carrierRoute": "C001",
    },
}

USPS_LOW_CONFIDENCE_RESPONSE = {
    "address": {
        "streetAddress": "742 EVERGREEN TER",
        "city": "SPRINGFIELD",
        "state": "IL",
        "ZIPCode": "62704",
    },
    "additionalInfo": {
        "DPVConfirmation": "N",
    },
}

USPS_EMPTY_RESPONSE: dict = {}


def _mock_usps_client(token_response=None, address_response=None, address_error=None):
    """Create a mock httpx.AsyncClient that returns USPS responses."""
    mock_client = AsyncMock()

    token_resp = MagicMock()
    token_resp.json.return_value = token_response or {
        "access_token": "test-token",
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    token_resp.raise_for_status = MagicMock()
    mock_client.post.return_value = token_resp

    if address_error:
        mock_client.get.side_effect = address_error
    else:
        addr_resp = MagicMock()
        addr_resp.json.return_value = (
            address_response if address_response is not None else USPS_SUCCESS_RESPONSE
        )
        addr_resp.raise_for_status = MagicMock()
        mock_client.get.return_value = addr_resp

    return mock_client


@pytest.fixture(autouse=True)
def _reset_token_cache():
    """Reset the module-level token cache between tests."""
    import agents.address_change.enrichment as mod

    mod._token = ""
    mod._token_expires_at = 0.0


@pytest.mark.asyncio
async def test_enrich_fills_missing_fields():
    """USPS fills in missing city, state, zip from partial address."""
    mock_client = _mock_usps_client(address_response=USPS_SUCCESS_RESPONSE)

    with patch("agents.address_change.enrichment.httpx.AsyncClient") as MockClient:
        MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await enrich_address(
            street="742 Evrgreen Ter",
            city="",
            state="",
            zip_code="",
        )

    assert result["enriched"] is True
    assert result["suggested"]["city"] == "SPRINGFIELD"
    assert result["suggested"]["state"] == "IL"
    assert result["suggested"]["zip_code"] == "62704"
    assert result["confidence"] == 0.98
    assert any("Added city" in c for c in result["changes"])
    assert any("Added state" in c for c in result["changes"])
    assert any("Added zip_code" in c for c in result["changes"])


@pytest.mark.asyncio
async def test_enrich_corrects_typos():
    """USPS corrects misspelled street and city."""
    mock_client = _mock_usps_client(address_response=USPS_SUCCESS_RESPONSE)

    with patch("agents.address_change.enrichment.httpx.AsyncClient") as MockClient:
        MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await enrich_address(
            street="742 Evrgreen Ter",
            city="Springfeld",
            state="IL",
            zip_code="62704",
        )

    assert result["enriched"] is True
    assert result["suggested"]["street"] == "742 EVERGREEN TER"
    assert any("Corrected street" in c for c in result["changes"])
    assert any("Corrected city" in c for c in result["changes"])


@pytest.mark.asyncio
async def test_enrich_no_changes_needed():
    """Address already matches USPS — no enrichment."""
    response = {
        "address": {
            "streetAddress": "123 Main St",
            "city": "Springfield",
            "state": "IL",
            "ZIPCode": "62701",
        },
        "additionalInfo": {"DPVConfirmation": "Y"},
    }
    mock_client = _mock_usps_client(address_response=response)

    with patch("agents.address_change.enrichment.httpx.AsyncClient") as MockClient:
        MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await enrich_address(
            street="123 Main St",
            city="Springfield",
            state="IL",
            zip_code="62701",
        )

    assert result["enriched"] is False
    assert result["changes"] == []


@pytest.mark.asyncio
async def test_enrich_low_confidence_rejected():
    """Low DPV confidence below threshold returns enriched=False."""
    mock_client = _mock_usps_client(address_response=USPS_LOW_CONFIDENCE_RESPONSE)

    with patch("agents.address_change.enrichment.httpx.AsyncClient") as MockClient:
        MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await enrich_address(
            street="742 Evrgreen Ter",
            city="",
            state="",
            zip_code="",
        )

    assert result["enriched"] is False
    assert "confidence too low" in result["reason"]


@pytest.mark.asyncio
async def test_enrich_usps_api_error():
    """USPS API failure returns enriched=False with reason."""
    mock_client = _mock_usps_client(
        address_error=httpx.HTTPStatusError(
            "503", request=MagicMock(), response=MagicMock()
        )
    )

    with patch("agents.address_change.enrichment.httpx.AsyncClient") as MockClient:
        MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await enrich_address(
            street="742 Evergreen Ter",
            city="",
            state="",
            zip_code="",
        )

    assert result["enriched"] is False
    assert "failed" in result["reason"].lower()


@pytest.mark.asyncio
async def test_enrich_empty_street_rejected():
    """No street address triggers immediate rejection without API call."""
    result = await enrich_address(street="", city="", state="", zip_code="")
    assert result["enriched"] is False
    assert "required" in result["reason"].lower()


@pytest.mark.asyncio
async def test_enrich_no_match():
    """USPS returns empty response -> enriched=False."""
    mock_client = _mock_usps_client(address_response=USPS_EMPTY_RESPONSE)

    with patch("agents.address_change.enrichment.httpx.AsyncClient") as MockClient:
        MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await enrich_address(
            street="999 Nonexistent Blvd",
            city="",
            state="",
            zip_code="",
        )

    assert result["enriched"] is False
    assert "no address" in result["reason"].lower()


def test_execute_incomplete_triggers_enrichment():
    """Incomplete address triggers USPS enrichment -> needs_confirmation."""
    from agents.address_change.agent import execute

    mock_enrichment = {
        "enriched": True,
        "suggested": {
            "street": "742 EVERGREEN TER",
            "city": "SPRINGFIELD",
            "state": "IL",
            "zip_code": "62704",
        },
        "confidence": 0.98,
        "changes": [
            "Added city: SPRINGFIELD",
            "Added state: IL",
            "Added zip_code: 62704",
        ],
    }

    with patch(
        "agents.address_change.agent.enrich_address",
        new=AsyncMock(return_value=mock_enrichment),
    ):
        result = execute(
            {
                "customer_id": "C-1001",
                "street": "742 Evergreen Ter",
                "city": "",
                "state": "",
                "zip_code": "",
                "effective_date": "2026-04-01",
            }
        )

    assert result["status"] == "needs_confirmation"
    assert result["suggested"]["city"] == "SPRINGFIELD"
    assert result["confidence"] == 0.98
    assert len(result["changes"]) == 3


@pytest.mark.asyncio
async def test_a2a_server_incomplete_address_triggers_enrichment():
    """Sending an incomplete address over live A2A HTTP returns input_required."""
    from agents.address_change.server import app

    mock_enrichment = {
        "enriched": True,
        "suggested": {
            "street": "742 EVERGREEN TER",
            "city": "SPRINGFIELD",
            "state": "IL",
            "zip_code": "62704",
        },
        "confidence": 0.98,
        "changes": [
            "Added city: SPRINGFIELD",
            "Added state: IL",
            "Added zip_code: 62704",
        ],
    }

    async with make_a2a_client(app) as client:
        with patch(
            "agents.address_change.agent.enrich_address",
            new=AsyncMock(return_value=mock_enrichment),
        ):
            resp = await client.post(
                "/",
                json=a2a_request(
                    {
                        "customer_id": "C-1001",
                        "street": "742 Evergreen Ter",
                        "effective_date": "2026-04-01",
                    }
                ),
            )

    assert resp.status_code == 200
    body = resp.json()
    result = extract_result(body)
    assert result["status"] == "needs_confirmation"
    assert result["suggested"]["zip_code"] == "62704"
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"


def test_execute_confirmed_skips_enrichment():
    """Confirmed data bypasses enrichment and processes directly."""
    from agents.address_change.agent import execute

    result = execute(
        {
            "customer_id": "C-1001",
            "street": "742 Evergreen Ter",
            "city": "Springfield",
            "state": "IL",
            "zip_code": "62704",
            "effective_date": "2026-04-01",
            "confirmed": True,
        }
    )

    assert result["status"] == "completed"
    assert result["customer_id"] == "C-1001"


def test_execute_complete_address_no_enrichment():
    """Complete address processes directly without enrichment."""
    from agents.address_change.agent import execute

    result = execute(
        {
            "customer_id": "C-1001",
            "street": "123 Main St",
            "city": "Springfield",
            "state": "IL",
            "zip_code": "62701",
            "effective_date": "2026-04-01",
        }
    )

    assert result["status"] == "completed"


def test_execute_missing_street_errors():
    """Missing street (always required) returns error."""
    from agents.address_change.agent import execute

    result = execute(
        {
            "customer_id": "C-1001",
            "effective_date": "2026-04-01",
        }
    )

    assert result["status"] == "error"
    assert any("street" in e for e in result["errors"])
