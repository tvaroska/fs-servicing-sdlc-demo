"""Read-only verification, timeline, export, notices, and auditor routes for `bank.records`."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from bank.common.clients import EgressClient, ServiceClientError
from bank.common.clients.records import (
    AuditExportResponse,
    AuditorReportResponse,
    ChainHeadResponse,
    NoticesListResponse,
    RequestTimelineResponse,
    VerifyLedgerResponse,
)
from bank.records.auditor import evaluate_audit_bundle
from bank.records.deps import (
    CHAIN_HEAD_READER_SERVICES,
    AuditViewerRole,
    CoreClientDep,
    CpClientDep,
    EgressClientDep,
    ReaderClaims,
    ServiceCaller,
    StoreDep,
)

router = APIRouter()


async def _collect_vendor_reconciliations(
    egress_typed: EgressClient,
    catalog_entries: list[dict[str, Any]],
) -> dict[str, Any] | None:
    approved_vendors = [
        str(entry["name"])
        for entry in catalog_entries
        if entry.get("kind") == "vendor" and entry.get("status") == "approved" and entry.get("name")
    ]
    merged_calls: list[dict[str, Any]] = []
    merged_cards: dict[str, Any] = {}
    by_vendor: dict[str, Any] = {}
    for vname in approved_vendors:
        try:
            vr = await egress_typed.get_vendor_reconciliation(vname, caller_agent="records")
        except (ServiceClientError, ValueError, FileNotFoundError, KeyError):
            return None
        by_vendor[vname] = vr
        merged_calls.extend(list(vr.get("calls") or []))
        raw_cards = vr.get("cards")
        if isinstance(raw_cards, Mapping):
            merged_cards.update(raw_cards)
    return {"calls": merged_calls, "cards": merged_cards, "vendors": by_vendor}


@router.get("/requests/{request_id}", response_model=RequestTimelineResponse)
async def get_request_timeline(
    request_id: str,
    records_store: StoreDep,
    claims: ReaderClaims,
) -> dict[str, Any]:
    if claims.role == "customer":
        raise HTTPException(
            status_code=403,
            detail="Staff role required to read request audit timelines",
        )
    return await records_store.get_request_timeline(request_id, viewer_role=claims.role)


@router.get("/verify", response_model=VerifyLedgerResponse)
async def verify_ledger(records_store: StoreDep) -> dict[str, Any]:
    return await records_store.verify_all()


@router.get("/audit-export", response_model=AuditExportResponse)
async def get_audit_export(
    records_store: StoreDep,
    viewer_role: AuditViewerRole,
) -> dict[str, Any]:
    return await records_store.export_all(viewer_role=viewer_role)


@router.get("/auditor-check", response_model=AuditorReportResponse)
async def get_auditor_check(
    records_store: StoreDep,
    cp_typed: CpClientDep,
    core_typed: CoreClientDep,
    egress_typed: EgressClientDep,
    viewer_role: AuditViewerRole,
) -> dict[str, Any]:
    export_data = await records_store.export_all(viewer_role=viewer_role)
    try:
        cat_models = await cp_typed.list_catalog(caller_service="records")
        catalog_entries: list[dict[str, Any]] | None = [
            m.model_dump(mode="json") for m in cat_models
        ]
    except ServiceClientError:
        catalog_entries = None

    core_receipts: list[dict[str, Any]] | None = None
    if core_typed is not None:
        try:
            core_receipts = await core_typed.get_reconciliation_receipts(agent_name="auditor")
        except (ServiceClientError, KeyError, FileNotFoundError):
            core_receipts = None

    vendor_recon = (
        await _collect_vendor_reconciliations(egress_typed, catalog_entries)
        if egress_typed is not None and catalog_entries is not None
        else None
    )
    return evaluate_audit_bundle(
        export_data,
        anchor_path=records_store.anchor_path,
        public_key_pem=records_store.public_key_pem,
        catalog_entries=catalog_entries,
        core_receipts=core_receipts,
        vendor_reconciliation=vendor_recon,
        now=records_store.now_utc(),
    )


@router.get("/chain-head", response_model=ChainHeadResponse)
async def get_chain_head(
    records_store: StoreDep,
    caller: ServiceCaller,
) -> dict[str, Any]:
    if caller not in CHAIN_HEAD_READER_SERVICES:
        raise HTTPException(
            status_code=403,
            detail=f"Service {caller!r} is not permitted to read chain head",
        )
    return await records_store.get_chain_head()


@router.get("/notices", response_model=NoticesListResponse)
async def get_notices(
    records_store: StoreDep,
    claims: ReaderClaims,
    customer: str | None = Query(default=None),
) -> dict[str, Any]:
    target_customer = customer
    for_staff = claims.role != "customer"
    if claims.role == "customer":
        if target_customer and target_customer != claims.sub:
            raise HTTPException(status_code=403, detail="Cannot view another customer's notices")
        target_customer = claims.sub
    notices = await records_store.list_notices(customer_id=target_customer, for_staff=for_staff)
    return {"notices": notices}
