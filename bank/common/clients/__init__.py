"""Shared pooled HTTP clients for cross-service communication (`ADR-012`)."""

from bank.common.clients.a2a import A2AClient, A2ARpcEnvelope
from bank.common.clients.base import BaseServiceClient, ServiceClientError
from bank.common.clients.control_plane import (
    ApprovalRecordModel,
    CatalogEntryModel,
    ControlPlaneClient,
    HandoffRecordModel,
    OtpSendResponseModel,
    OtpVerifyResponseModel,
    PolicyDecisionModel,
)
from bank.common.clients.core import (
    CoreClient,
    CustomerFactsResponse,
    CustomerHandlesResponse,
)
from bank.common.clients.egress import EgressClient, VendorA2AResponse
from bank.common.clients.records import (
    AuditExportResponse,
    AuditorReportResponse,
    ChainHeadResponse,
    RecordsClient,
    VerifyLedgerResponse,
)

__all__ = [
    "A2AClient",
    "A2ARpcEnvelope",
    "ApprovalRecordModel",
    "AuditExportResponse",
    "AuditorReportResponse",
    "BaseServiceClient",
    "CatalogEntryModel",
    "ChainHeadResponse",
    "ControlPlaneClient",
    "CoreClient",
    "CustomerFactsResponse",
    "CustomerHandlesResponse",
    "EgressClient",
    "HandoffRecordModel",
    "OtpSendResponseModel",
    "OtpVerifyResponseModel",
    "PolicyDecisionModel",
    "RecordsClient",
    "ServiceClientError",
    "VendorA2AResponse",
    "VerifyLedgerResponse",
]
