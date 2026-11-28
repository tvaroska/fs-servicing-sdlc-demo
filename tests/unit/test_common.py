"""Unit tests for `bank.common` contracts, tokens, storage parity, and `ServicingAgentExecutor`."""

from __future__ import annotations

import ast
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2a.types import AgentSkill
from google.adk.agents import LlmAgent
from google.adk.agents.context import Context
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.workflow import START, FunctionNode, Workflow
from google.genai import types as genai_types
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, UniqueConstraint

from bank.common.a2a_server import ServicingAgentExecutor, create_servicing_app
from bank.common.adk import AdkServicingAgentExecutor, build_litellm_model
from bank.common.approval import (
    ApprovalStepRecord,
    ApprovalTokenError,
    compute_values_hash,
    issue_approval_token,
    verify_approval_token,
)
from bank.common.canonical import (
    canonical_json,
    hmac_customer_id,
    sha256_canonical,
)
from bank.common.identity import (
    IdentityTokenError,
    issue_identity_token,
    verify_identity_token,
)
from bank.common.ids import (
    HEADER_LITELLM_METADATA,
    META_CONVERSATION_ID,
    META_IDENTITY,
    META_REQUEST_ID,
    build_litellm_metadata_header,
    new_approval_id,
    new_conversation_id,
    new_handoff_id,
    new_notice_id,
    new_receipt_id,
    new_request_id,
    new_vendor_call_id,
)
from bank.common.keys import (
    MissingKeyMaterialError,
    generate_ed25519_keypair_pem,
    load_agent_keys,
    load_egress_keys,
    load_model_keys,
    load_private_key_pem,
    load_public_key_pem,
    load_service_keys,
    write_all_keys,
)
from bank.common.money import MoneyError, format_money, parse_money
from bank.common.servicing import (
    SERVICING_EXTENSION_URI,
    ServiceResult,
    ServicingPayload,
    SkillExtensionSpec,
    build_servicing_agent_card,
    extract_servicing_extension,
    sign_agent_card,
    verify_agent_card_signature,
)
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_ulid_id_formats_and_litellm_header() -> None:
    req_id = new_request_id()
    conv_id = new_conversation_id()
    vcall_id = new_vendor_call_id()
    appr_id = new_approval_id()
    rcpt_id = new_receipt_id()
    hoff_id = new_handoff_id()
    ntc_id = new_notice_id()

    assert req_id.startswith("req_") and len(req_id) == 30
    assert conv_id.startswith("conv_") and len(conv_id) == 31
    assert vcall_id.startswith("vcall_")
    assert appr_id.startswith("appr_")
    assert rcpt_id.startswith("rcpt_")
    assert hoff_id.startswith("hoff_")
    assert ntc_id.startswith("ntc_")

    hdr = build_litellm_metadata_header(req_id, conv_id, "orchestrator")
    assert HEADER_LITELLM_METADATA in hdr
    assert req_id in hdr[HEADER_LITELLM_METADATA]
    assert conv_id in hdr[HEADER_LITELLM_METADATA]


def test_canonical_json_and_hashes() -> None:
    payload_a = {
        "b": Decimal("5200"),
        "a": date(2026, 3, 15),
        "ts": datetime(2026, 3, 15, 12, 0, tzinfo=UTC),
    }
    payload_b = {
        "ts": "2026-03-15T12:00:00Z",
        "a": "2026-03-15",
        "b": "5200.00",
    }
    assert canonical_json(payload_a) == canonical_json(payload_b)
    assert sha256_canonical(payload_a) == sha256_canonical(payload_b)

    with pytest.raises(ValueError):
        canonical_json({"bad": Decimal("NaN")})
    with pytest.raises(ValueError):
        canonical_json({"bad": float("inf")})

    h1 = hmac_customer_id("CUST001")
    h2 = hmac_customer_id("CUST002")
    assert h1.startswith("cust_hmac_")
    assert h1 != h2
    assert "CUST001" not in h1


@pytest.mark.parametrize(
    "bad_val",
    [
        "nan",
        "inf",
        "-inf",
        -1,
        0,
        750.0,
        0.01,
        "10.999",
        Decimal("0.005"),
        True,
        False,
        None,
        "abc",
    ],
)
def test_money_refuses_invalid_inputs(bad_val: Any) -> None:
    with pytest.raises(MoneyError):
        parse_money(bad_val)


def test_money_valid_and_formatted() -> None:
    assert parse_money("750") == Decimal("750.00")
    assert parse_money("$5,200.50") == Decimal("5200.50")
    assert parse_money(0, allow_zero=True) == Decimal("0.00")
    assert format_money("5200") == "$5,200.00"


def test_identity_token_lifecycle() -> None:
    token = issue_identity_token("CUST001", "customer")
    claims = verify_identity_token(token, expected_role="customer")
    assert claims.sub == "CUST001"
    assert claims.role == "customer"
    assert claims.iss == "springfield-web"
    assert claims.aud == "springfield-bank"

    with pytest.raises(IdentityTokenError):
        verify_identity_token(token, expected_role="ops")

    expired_token = issue_identity_token("CUST001", "customer", now=1_000_000, ttl_seconds=60)
    with pytest.raises(IdentityTokenError):
        verify_identity_token(expired_token)

    other_priv, _ = generate_ed25519_keypair_pem()
    forged = issue_identity_token("CUST001", "customer", private_key_pem=other_priv)
    with pytest.raises(IdentityTokenError):
        verify_identity_token(forged)


def test_approval_token_lifecycle_and_values_hash() -> None:
    values = {
        "account_id": "ACC-1001",
        "payout_account_id": "ACC-1002",
        "amount": Decimal("5200.00"),
        "reason": "voluntary",
    }
    steps = [
        ApprovalStepRecord(type="consent", at="2026-03-15T10:00:00Z"),
        ApprovalStepRecord(type="otp", at="2026-03-15T10:01:00Z"),
        ApprovalStepRecord(
            type="staff",
            by="priya",
            callback="reached",
            at="2026-03-15T10:05:00Z",
        ),
    ]
    token = issue_approval_token(
        aud="close_account",
        sub="CUST001",
        act="close_account",
        values=values,
        steps=steps,
        policy_hash="pol_sha_123",
        request_id="req_test1",
    )
    claims = verify_approval_token(
        token,
        expected_aud="close_account",
        expected_sub="CUST001",
        expected_act="close_account",
        expected_values={
            "reason": "voluntary",
            "amount": "5200.00",
            "payout_account_id": "ACC-1002",
            "account_id": "ACC-1001",
        },
    )
    assert claims.vals == compute_values_hash(values)
    assert len(claims.steps) == 3

    # Tampered values (e.g. changing payout destination) must fail verification
    with pytest.raises(ApprovalTokenError, match="values hash mismatch"):
        verify_approval_token(
            token,
            expected_aud="close_account",
            expected_sub="CUST001",
            expected_act="close_account",
            expected_values={**values, "payout_account_id": "ACC-9999"},
        )

    # Wrong audience must fail
    with pytest.raises(ApprovalTokenError):
        verify_approval_token(token, expected_aud="open_account")

    # A-7: expected_aud is required and non-empty
    with pytest.raises(ApprovalTokenError, match="expected audience"):
        verify_approval_token(token, expected_aud="")
    with pytest.raises(TypeError):
        verify_approval_token(token)  # type: ignore[call-arg]


def test_servicing_agent_card_extension_and_jws_signature() -> None:
    card = build_servicing_agent_card(
        name="card_services",
        description="External card processor",
        url="http://localhost:8401",
        version="2.0.0",
        display_name="Card Services Vendor",
        owner="External Card Processor Inc.",
        risk_tier="low",
        skills=[
            AgentSkill(
                id="freeze_card",
                name="Freeze Card",
                description="Freeze an active card",
                tags=["card"],
            ),
            AgentSkill(
                id="replace_card",
                name="Replace Card",
                description="Ship a replacement card",
                tags=["card"],
            ),
        ],
        skill_specs={
            "freeze_card": SkillExtensionSpec(
                input_schema={"type": "object", "properties": {"card_token": {"type": "string"}}},
                data_scope=["card_token"],
            ),
            "replace_card": SkillExtensionSpec(
                input_schema={"type": "object", "properties": {"card_token": {"type": "string"}}},
                data_scope=["card_token", "mailing_address"],
            ),
        },
    )
    ext = extract_servicing_extension(card)
    assert ext.display_name == "Card Services Vendor"
    assert ext.skills["replace_card"].data_scope == ["card_token", "mailing_address"]
    assert card.capabilities.extensions is not None
    assert card.capabilities.extensions[0].uri == SERVICING_EXTENSION_URI

    priv_pem = load_private_key_pem("card_vendor")
    pub_pem = load_public_key_pem("card_vendor")
    signed_card = sign_agent_card(card, priv_pem, kid="card-vendor-v1")
    assert verify_agent_card_signature(signed_card, pub_pem) is True

    from bank.common.servicing import dict_to_agent_card

    # Mutating the card after signing must invalidate the JWS signature
    tampered = dict_to_agent_card(signed_card)
    tampered.version = "2.0.1"
    assert verify_agent_card_signature(tampered, pub_pem) is False


def test_gen_keys_and_litellm_helper(tmp_path: Path) -> None:
    out_dir = write_all_keys(tmp_path / "secrets")
    assert (out_dir / "web_identity.ed25519").is_file()
    assert (out_dir / "records_signing.ed25519.pub").is_file()
    assert (out_dir / "service_keys.yaml").is_file()
    assert (out_dir / "agent_keys.yaml").is_file()

    llm = build_litellm_model(
        "orchestrator",
        gateway_url="http://localhost:4000/v1",
        request_id="req_123",
        conversation_id="conv_456",
    )
    assert llm.model == "openai/fs-default"


def test_two_key_generation_runs_produce_different_keys(tmp_path: Path) -> None:
    dir1 = write_all_keys(tmp_path / "run1")
    dir2 = write_all_keys(tmp_path / "run2")

    for name in ("web_identity", "control_plane_approval", "records_signing", "card_vendor"):
        priv1 = load_private_key_pem(name, dir1)
        priv2 = load_private_key_pem(name, dir2)
        pub1 = load_public_key_pem(name, dir1)
        pub2 = load_public_key_pem(name, dir2)
        assert priv1 != priv2
        assert pub1 != pub2
        assert ((dir1 / f"{name}.ed25519").stat().st_mode & 0o777) == 0o600
        assert ((dir1 / f"{name}.ed25519.pub").stat().st_mode & 0o777) == 0o600

    assert load_service_keys(dir1) != load_service_keys(dir2)
    assert load_agent_keys(dir1) != load_agent_keys(dir2)
    assert load_model_keys(dir1) != load_model_keys(dir2)
    assert load_egress_keys(dir1) != load_egress_keys(dir2)
    for fname in ("service_keys.yaml", "agent_keys.yaml", "model_keys.yaml", "egress_keys.yaml"):
        assert ((dir1 / fname).stat().st_mode & 0o777) == 0o600
    assert (dir1 / "services" / "address_change.yaml").is_file()
    assert (dir1 / "services" / "card_vendor.yaml").is_file()


def test_per_service_secret_bundle_loading(tmp_path: Path) -> None:
    """Verify key loaders work when only a single service bundle is mounted (Fix 2)."""
    full_dir = write_all_keys(tmp_path / "full")
    isolated = tmp_path / "isolated_address_change"
    (isolated / "services").mkdir(parents=True)
    bundle_text = (full_dir / "services" / "address_change.yaml").read_text(encoding="utf-8")
    (isolated / "services" / "address_change.yaml").write_text(bundle_text, encoding="utf-8")

    # Top-level YAML manifests are NOT present in `isolated`, only `services/address_change.yaml`
    svc_keys = load_service_keys(isolated)
    agent_keys = load_agent_keys(isolated)
    model_keys = load_model_keys(isolated)
    egress_keys = load_egress_keys(isolated)

    assert set(svc_keys.keys()) == {"address_change"}
    assert svc_keys["address_change"] == load_service_keys(full_dir)["address_change"]
    assert set(agent_keys.keys()) == {"address_change"}
    assert agent_keys["address_change"] == load_agent_keys(full_dir)["address_change"]
    assert set(model_keys.keys()) == {"address_change"}
    assert model_keys["address_change"] == load_model_keys(full_dir)["address_change"]
    assert set(egress_keys.keys()) == {"address_change"}
    assert egress_keys["address_change"] == load_egress_keys(full_dir)["address_change"]


@pytest.mark.asyncio
async def test_key_loaders_and_services_fail_closed_when_keys_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "missing_secrets"
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        load_private_key_pem("web_identity", empty_dir)
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        load_public_key_pem("web_identity", empty_dir)
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        load_service_keys(empty_dir)
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        load_agent_keys(empty_dir)
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        load_model_keys(empty_dir)
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        load_egress_keys(empty_dir)

    monkeypatch.setenv("FS_SECRETS_DIR", str(empty_dir))
    from bank.control_plane.store import ControlPlaneStore
    from bank.core.store import CoreStore
    from bank.records.store import RecordsStore

    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        await RecordsStore().initialize()
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        await ControlPlaneStore().initialize()
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        await CoreStore().initialize(seed=False)
    with pytest.raises(MissingKeyMaterialError, match=r"gen_keys\.py"):
        ServicingAgentExecutor("mail_hold", handler=lambda p, m: ServiceResult(status="ready"))


def test_zero_sqlalchemy_orm_imports_in_bank() -> None:
    """AST hygiene check (`~/projects/AGENTS.md §3.2`): zero `sqlalchemy.orm` imports."""
    bank_dir = REPO_ROOT / "bank"
    for py_file in bank_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("sqlalchemy.orm"), (
                        f"Forbidden sqlalchemy.orm import in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("sqlalchemy.orm"), (
                    f"Forbidden sqlalchemy.orm import in {py_file}"
                )


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_storage_backend_parity(backend_kind: str, tmp_path: Path) -> None:
    meta = MetaData()
    Table(
        "items",
        meta,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("code", String(32), nullable=False, unique=True),
        Column("label", String(64), nullable=False),
    )
    backend: StorageBackend
    if backend_kind == "memory":
        backend = InMemoryBackend(meta)
    else:
        db_file = tmp_path / "parity.db"
        backend = SqlBackend(meta, f"sqlite+aiosqlite:///{db_file}")

    await backend.initialize()
    try:
        r1 = await backend.insert_row("items", {"code": "A1", "label": "First"})
        r2 = await backend.insert_row("items", {"code": "B2", "label": "Second"})
        assert r1["id"] == 1
        assert r2["id"] == 2

        with pytest.raises(ValueError):
            await backend.insert_row("items", {"code": "A1", "label": "Duplicate"})

        assert await backend.count_rows("items") == 2
        fetched = await backend.select_one("items", where={"code": "B2"})
        assert fetched is not None and fetched["label"] == "Second"

        updated = await backend.update_rows(
            "items", where={"code": "B2"}, values={"label": "Updated"}
        )
        assert updated == 1
        fetched_after = await backend.select_one("items", where={"code": "B2"})
        assert fetched_after is not None and fetched_after["label"] == "Updated"

        deleted = await backend.delete_rows("items", where={"code": "A1"})
        assert deleted == 1
        assert await backend.count_rows("items") == 1

        # Verify atomic transaction rollback and commit parity
        with pytest.raises(RuntimeError, match="abort_tx"):
            async with backend.transaction() as tx:
                await tx.insert_row("items", {"code": "C3", "label": "RolledBack"})
                await tx.update_rows("items", where={"code": "B2"}, values={"label": "Dirty"})
                msg = "abort_tx"
                raise RuntimeError(msg)
        assert await backend.select_one("items", where={"code": "C3"}) is None
        clean_b2 = await backend.select_one("items", where={"code": "B2"})
        assert clean_b2 is not None and clean_b2["label"] == "Updated"

        async with backend.transaction() as tx:
            await tx.insert_row("items", {"code": "C3", "label": "Committed"})
        committed_c3 = await backend.select_one("items", where={"code": "C3"})
        assert committed_c3 is not None and committed_c3["label"] == "Committed"
    finally:
        await backend.close()

    # Verify composite UniqueConstraint((jti, step)) parity across backends
    comp_meta = MetaData()
    Table(
        "idemp",
        comp_meta,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("jti", String(64), nullable=False),
        Column("step", String(32), nullable=False),
        UniqueConstraint("jti", "step", name="uq_jti_step"),
    )
    comp_backend: StorageBackend = (
        InMemoryBackend(comp_meta)
        if backend_kind == "memory"
        else SqlBackend(comp_meta, f"sqlite+aiosqlite:///{tmp_path / 'comp.db'}")
    )
    await comp_backend.initialize()
    try:
        await comp_backend.insert_row("idemp", {"jti": "j1", "step": "fund"})
        await comp_backend.insert_row("idemp", {"jti": "j1", "step": "open"})
        with pytest.raises(ValueError):
            await comp_backend.insert_row("idemp", {"jti": "j1", "step": "fund"})
    finally:
        await comp_backend.close()

    # Verify explicit None vs scalar default, NULL ordering (ASC/DESC), and unknown column KeyError
    edge_meta = MetaData()
    Table(
        "edge_rows",
        edge_meta,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tag", String(32), nullable=True, default="fallback_tag"),
        Column("labels", JSON, nullable=False, default=list),
        Column("rank", Integer, nullable=True),
        Column("req_col", String(32), nullable=False),
    )
    edge_backend: StorageBackend = (
        InMemoryBackend(edge_meta)
        if backend_kind == "memory"
        else SqlBackend(edge_meta, f"sqlite+aiosqlite:///{tmp_path / 'edge.db'}")
    )
    await edge_backend.initialize()
    try:
        e1 = await edge_backend.insert_row("edge_rows", {"req_col": "omit_tag", "rank": 20})
        e2 = await edge_backend.insert_row(
            "edge_rows", {"req_col": "explicit_none_a", "tag": None, "rank": None}
        )
        e3 = await edge_backend.insert_row(
            "edge_rows", {"req_col": "explicit_none_b", "tag": "custom", "rank": None}
        )
        e4 = await edge_backend.insert_row("edge_rows", {"req_col": "low_rank", "rank": 5})
        assert e1["tag"] == "fallback_tag"
        assert e1["labels"] == []
        assert e2["tag"] is None
        assert e3["tag"] == "custom"
        assert e4["rank"] == 5

        # Explicit integer PK must advance auto-increment counter in both backends
        e_jump = await edge_backend.insert_row(
            "edge_rows", {"id": 42, "req_col": "jump_pk", "rank": 1}
        )
        e_after = await edge_backend.insert_row("edge_rows", {"req_col": "after_jump", "rank": 2})
        assert e_jump["id"] == 42
        assert e_after["id"] == 43

        with pytest.raises(ValueError):
            await edge_backend.insert_row("edge_rows", {"req_col": None})

        asc_rows = await edge_backend.select_rows("edge_rows", order_by="rank", descending=False)
        assert [r["rank"] for r in asc_rows] == [None, None, 1, 2, 5, 20]

        desc_rows = await edge_backend.select_rows("edge_rows", order_by="rank", descending=True)
        assert [r["rank"] for r in desc_rows] == [20, 5, 2, 1, None, None]

        with pytest.raises(KeyError):
            await edge_backend.select_rows("edge_rows", where={"no_such_col": "x"})
        with pytest.raises(KeyError):
            await edge_backend.select_rows("edge_rows", order_by="no_such_col")
        with pytest.raises(KeyError):
            await edge_backend.update_rows(
                "edge_rows", where={"id": 42}, values={"no_such_col": "x"}
            )
        assert await edge_backend.update_rows("edge_rows", where={"id": 42}, values={}) == 1
    finally:
        await edge_backend.close()


@pytest.mark.asyncio
async def test_servicing_agent_executor_plain_and_adk_workflow(tmp_path: Path) -> None:
    from bank.records.server import create_records_app
    from bank.records.store import RECORDS_METADATA, RecordsStore
    from tests.conftest import make_asgi_cp_client

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    _cp_store_tmp, cp_client_tmp = await make_asgi_cp_client()
    rec_app = create_records_app(store=rec_store, control_plane_client=cp_client_tmp)
    card = build_servicing_agent_card(
        name="close_account",
        description="Close account workflow specialist",
        url="http://specialist",
        version="1.0.0",
        display_name="Close Account",
        owner="Springfield IT",
        risk_tier="high",
        skills=[
            AgentSkill(
                id="close_account",
                name="Close Account",
                description="Close account",
                tags=["account"],
            )
        ],
        skill_specs={
            "close_account": SkillExtensionSpec(
                input_schema={"type": "object"},
                data_scope=["account_id"],
            )
        },
    )

    def step_transfer(account_id: str, ctx: Context) -> dict[str, Any]:
        ctx.state["transferred_from"] = account_id
        return {"step": "transfer_done"}

    def step_close(transferred_from: str, ctx: Context) -> dict[str, Any]:
        res = ServiceResult(
            status="completed",
            receipt={"receipt_id": "rcpt_wf_1", "closed": transferred_from},
        ).model_dump(mode="json", exclude_none=True)
        ctx.state["service_result"] = res
        return res

    n1 = FunctionNode(func=step_transfer, name="step_transfer")
    n2 = FunctionNode(func=step_close, name="step_close")
    wf = Workflow(name="close_wf", edges=[(START, n1), (n1, n2)])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        executor = AdkServicingAgentExecutor(
            "close_account", adk_node=wf, records_client=rec_client
        )
        app = create_servicing_app(agent_card=card, executor=executor)

        orch_key = str(load_agent_keys()["orchestrator"]["key"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://specialist") as client:
            rpc_req = {
                "jsonrpc": "2.0",
                "id": "1",
                "method": "SendMessage",
                "params": {
                    "message": {
                        "messageId": "m1",
                        "role": "ROLE_USER",
                        "parts": [
                            {
                                "data": ServicingPayload(
                                    mode="execute",
                                    skill="close_account",
                                    values={"account_id": "ACC-1001"},
                                ).model_dump(mode="json")
                            }
                        ],
                    },
                    "metadata": {
                        META_REQUEST_ID: "req_wf_1",
                        META_CONVERSATION_ID: "conv_wf_1",
                        META_IDENTITY: "tok_id",
                    },
                },
            }
            resp = await client.post(
                "/",
                json=rpc_req,
                headers={"A2A-Version": "1.0", "x-fs-agent-key": orch_key},
            )
            assert resp.status_code == 200
            body = resp.json()
            task = body["result"]["task"]
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            artifact_data = task["artifacts"][0]["parts"][0]["data"]
            assert artifact_data["status"] == "completed"
            assert artifact_data["receipt"]["closed"] == "ACC-1001"
    await rec_store.close()


class _QuestionLlm(BaseLlm):
    model: str = "question-llm"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del llm_request, stream
        yield LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text="Is there an apartment number?")],
            )
        )


@pytest.mark.asyncio
async def test_servicing_agent_executor_llm_question_emits_input_required(tmp_path: Path) -> None:
    from bank.records.server import create_records_app
    from bank.records.store import RECORDS_METADATA, RecordsStore
    from tests.conftest import make_asgi_cp_client

    rec_store = RecordsStore(
        backend=InMemoryBackend(RECORDS_METADATA), anchor_path=tmp_path / "anchors.log"
    )
    await rec_store.initialize()
    _cp_store_tmp, cp_client_tmp = await make_asgi_cp_client()
    rec_app = create_records_app(store=rec_store, control_plane_client=cp_client_tmp)
    card = build_servicing_agent_card(
        name="address_change",
        description="Address specialist",
        url="http://specialist",
        version="1.0.0",
        display_name="Address Change",
        owner="Springfield IT",
        risk_tier="low",
        skills=[
            AgentSkill(
                id="address_change",
                name="Address Change",
                description="Change address",
                tags=["address"],
            )
        ],
        skill_specs={
            "address_change": SkillExtensionSpec(
                input_schema={"type": "object"},
                data_scope=["address"],
            )
        },
    )
    llm_agent = LlmAgent(name="address_change", model=_QuestionLlm(), instruction="Ask follow-ups.")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
    ) as rec_client:
        executor = AdkServicingAgentExecutor(
            "address_change", adk_node=llm_agent, records_client=rec_client
        )
        app = create_servicing_app(agent_card=card, executor=executor)

        orch_key = str(load_agent_keys()["orchestrator"]["key"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://specialist") as client:
            rpc_req = {
                "jsonrpc": "2.0",
                "id": "1",
                "method": "SendMessage",
                "params": {
                    "message": {
                        "messageId": "m1",
                        "role": "ROLE_USER",
                        "parts": [
                            {
                                "data": ServicingPayload(
                                    mode="prepare",
                                    skill="address_change",
                                    values={"street": "742 Evergreen Ter"},
                                ).model_dump(mode="json")
                            }
                        ],
                    },
                    "metadata": {META_REQUEST_ID: "req_addr_1"},
                },
            }
            resp = await client.post(
                "/",
                json=rpc_req,
                headers={"A2A-Version": "1.0", "x-fs-agent-key": orch_key},
            )
            assert resp.status_code == 200
            task = resp.json()["result"]["task"]
            assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
            artifact_data = task["artifacts"][0]["parts"][0]["data"]
            assert artifact_data["status"] == "input_required"
            assert "apartment number" in artifact_data["question"]
    await rec_store.close()
