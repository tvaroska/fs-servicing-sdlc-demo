"""Customer catalog/notice views and role-allowlisted staff proxy routes (`:8300`)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from bank.channel.deps import (
    CpClientDep,
    CustomerAuth,
    RecClientDep,
    upstream_error_response,
)
from bank.common.clients import BaseServiceClient, ServiceClientError
from bank.common.http_auth import verify_identity_or_raise
from bank.common.ids import HEADER_IDENTITY

router = APIRouter()

_CONTROL_PLANE_ROLE_ALLOWLIST: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "ops": (
        ("GET", re.compile(r"^queue$")),
        ("POST", re.compile(r"^queue/[^/]+/callback$")),
        ("POST", re.compile(r"^queue/[^/]+/decision$")),
    ),
    "risk": (
        ("GET", re.compile(r"^catalog$")),
        ("POST", re.compile(r"^catalog/vendor-cards$")),
        ("POST", re.compile(r"^catalog/[^/]+/review$")),
        ("POST", re.compile(r"^catalog/[^/]+/second-approval$")),
        ("POST", re.compile(r"^catalog/[^/]+/suspend$")),
    ),
    "coo": (
        ("GET", re.compile(r"^catalog$")),
        ("POST", re.compile(r"^catalog/vendor-cards$")),
        ("POST", re.compile(r"^catalog/[^/]+/review$")),
        ("POST", re.compile(r"^catalog/[^/]+/second-approval$")),
        ("POST", re.compile(r"^catalog/[^/]+/suspend$")),
    ),
    "auditor": (),
}

_RECORDS_ROLE_ALLOWLIST: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "ops": (("GET", re.compile(r"^requests/[^/]+$")),),
    "risk": (
        ("GET", re.compile(r"^auditor-check$")),
        ("GET", re.compile(r"^audit-export$")),
        ("GET", re.compile(r"^verify$")),
        ("GET", re.compile(r"^notices$")),
        ("GET", re.compile(r"^requests/[^/]+$")),
    ),
    "coo": (
        ("GET", re.compile(r"^auditor-check$")),
        ("GET", re.compile(r"^audit-export$")),
        ("GET", re.compile(r"^verify$")),
        ("GET", re.compile(r"^notices$")),
        ("GET", re.compile(r"^requests/[^/]+$")),
    ),
    "auditor": (
        ("GET", re.compile(r"^auditor-check$")),
        ("GET", re.compile(r"^audit-export$")),
        ("GET", re.compile(r"^verify$")),
        ("GET", re.compile(r"^notices$")),
        ("GET", re.compile(r"^requests/[^/]+$")),
    ),
}


def _normalize_proxy_subpath(subpath: str) -> str | None:
    """Normalize a staff proxy subpath and reject traversal, encodings, or control characters."""
    if not subpath:
        return None
    decoded = unquote(subpath)
    for candidate in (subpath, decoded):
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
            return None
        if "\\" in candidate or "?" in candidate or "#" in candidate:
            return None
    if "%" in subpath or "%" in decoded:
        return None
    raw_stripped = decoded.strip("/")
    if not raw_stripped or "//" in raw_stripped:
        return None
    segments = raw_stripped.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        return None
    return "/".join(segments)


def _is_proxy_route_allowed(
    allowlist: dict[str, tuple[tuple[str, re.Pattern[str]], ...]],
    *,
    role: str,
    method: str,
    clean_path: str,
) -> bool:
    rules = allowlist.get(role, ())
    upper_method = method.upper()
    return any(m == upper_method and pat.match(clean_path) is not None for m, pat in rules)


async def _forward_staff_proxy(
    client: BaseServiceClient,
    allowlist: dict[str, tuple[tuple[str, re.Pattern[str]], ...]],
    *,
    subpath: str,
    request: Request,
    identity_token: str | None,
) -> JSONResponse:
    claims = verify_identity_or_raise(
        identity_token,
        expected_role={"ops", "risk", "coo", "auditor"},
        missing_detail="Missing x-fs-identity",
    )
    clean_path = _normalize_proxy_subpath(subpath)
    if clean_path is None or not _is_proxy_route_allowed(
        allowlist, role=claims.role, method=request.method, clean_path=clean_path
    ):
        return JSONResponse(
            status_code=403,
            content={"detail": f"Role {claims.role!r} is not permitted on /{subpath}"},
        )

    body_bytes = await request.body()
    try:
        resp = await client.proxy_request(
            request.method,
            clean_path,
            identity_token=str(identity_token),
            params=dict(request.query_params),
            content=body_bytes if body_bytes else None,
            content_type=request.headers.get("content-type", "application/json"),
        )
        try:
            payload = resp.json()
        except ValueError:
            status_code = resp.status_code if resp.status_code >= 400 else 502
            snippet = resp.text.strip()[:200]
            msg = (
                f"Upstream {client.service_name} returned non-JSON HTTP {resp.status_code}"
                + (f": {snippet}" if snippet else "")
            )
            return JSONResponse(
                status_code=status_code,
                content={
                    "code": f"upstream_non_json_{resp.status_code}",
                    "message": msg,
                    "detail": msg,
                },
            )
        return JSONResponse(status_code=resp.status_code, content=payload)
    except ServiceClientError as exc:
        return upstream_error_response(exc)


@router.get("/catalog/approved")
async def get_catalog_approved(
    cp_typed: CpClientDep,
    auth: CustomerAuth,
) -> Any:
    _, token_str = auth
    try:
        entries = await cp_typed.list_approved_catalog(identity_token=token_str)
        return {"agents": [e.model_dump(mode="json") for e in entries]}
    except ServiceClientError as exc:
        return upstream_error_response(exc)


@router.get("/notices")
async def get_customer_notices(
    rec_typed: RecClientDep,
    auth: CustomerAuth,
) -> Any:
    claims, token_str = auth
    try:
        res = await rec_typed.list_notices(identity_token=token_str, customer_id=claims.sub)
        return {"notices": [n.model_dump(mode="json") for n in res.notices]}
    except ServiceClientError as exc:
        return upstream_error_response(exc)


@router.get("/phone")
async def get_customer_phone(
    rec_typed: RecClientDep,
    auth: CustomerAuth,
) -> Any:
    claims, token_str = auth
    try:
        res = await rec_typed.list_notices(identity_token=token_str, customer_id=claims.sub)
        sms = [n.model_dump(mode="json") for n in res.notices if n.channel == "sms"]
        return {"messages": sms}
    except ServiceClientError as exc:
        return upstream_error_response(exc)


@router.get("/proxy/control-plane/{subpath:path}", operation_id="proxy_control_plane_get")
async def proxy_control_plane_get(
    subpath: str,
    request: Request,
    cp_typed: CpClientDep,
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> JSONResponse:
    return await _forward_staff_proxy(
        cp_typed,
        _CONTROL_PLANE_ROLE_ALLOWLIST,
        subpath=subpath,
        request=request,
        identity_token=identity_token,
    )


@router.post("/proxy/control-plane/{subpath:path}", operation_id="proxy_control_plane_post")
async def proxy_control_plane_post(
    subpath: str,
    request: Request,
    cp_typed: CpClientDep,
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> JSONResponse:
    return await _forward_staff_proxy(
        cp_typed,
        _CONTROL_PLANE_ROLE_ALLOWLIST,
        subpath=subpath,
        request=request,
        identity_token=identity_token,
    )


@router.get("/proxy/records/{subpath:path}", operation_id="proxy_records_get")
async def proxy_records_get(
    subpath: str,
    request: Request,
    rec_typed: RecClientDep,
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> JSONResponse:
    return await _forward_staff_proxy(
        rec_typed,
        _RECORDS_ROLE_ALLOWLIST,
        subpath=subpath,
        request=request,
        identity_token=identity_token,
    )


@router.post("/proxy/records/{subpath:path}", operation_id="proxy_records_post")
async def proxy_records_post(
    subpath: str,
    request: Request,
    rec_typed: RecClientDep,
    identity_token: str | None = Header(default=None, alias=HEADER_IDENTITY),
) -> JSONResponse:
    return await _forward_staff_proxy(
        rec_typed,
        _RECORDS_ROLE_ALLOWLIST,
        subpath=subpath,
        request=request,
        identity_token=identity_token,
    )
