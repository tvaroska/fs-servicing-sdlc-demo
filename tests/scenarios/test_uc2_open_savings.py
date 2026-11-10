"""End-to-end HTTP scenario tests for Use Case 2: Open Savings Account (`ADR-012`)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from bank.channel.conversations import CHANNEL_METADATA, ConversationStore
from bank.channel.server import create_channel_app
from bank.common.identity import issue_identity_token
from bank.common.ids import HEADER_IDENTITY
from bank.common.store import InMemoryBackend, SqlBackend, StorageBackend
from bank.control_plane.server import create_control_plane_app
from bank.control_plane.store import CONTROL_PLANE_METADATA, ControlPlaneStore
from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore
from bank.orchestrator.server import create_orchestrator_app
from bank.records.server import create_records_app
from bank.records.store import RECORDS_METADATA, RecordsStore
from scripts.register_agents import register_all_internal_agents
from specialists.open_account.server import create_open_account_app
from tests.conftest import wired_model_gateway


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_uc2_open_savings_and_sanctions_stop(
    backend_kind: str,
    tmp_path: Path,
) -> None:
    """Verify UC2 ($7500 typo -> $750 -> disclosure -> rate handoff -> consent & sanctions)."""
    rec_backend: StorageBackend
    cp_backend: StorageBackend
    core_backend: StorageBackend
    chan_backend: StorageBackend
    if backend_kind == "memory":
        rec_backend = InMemoryBackend(RECORDS_METADATA)
        cp_backend = InMemoryBackend(CONTROL_PLANE_METADATA)
        core_backend = InMemoryBackend(CORE_METADATA)
        chan_backend = InMemoryBackend(CHANNEL_METADATA)
    else:
        rec_backend = SqlBackend(RECORDS_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'rec.db'}")
        cp_backend = SqlBackend(
            CONTROL_PLANE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'cp.db'}"
        )
        core_backend = SqlBackend(CORE_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'core.db'}")
        chan_backend = SqlBackend(CHANNEL_METADATA, f"sqlite+aiosqlite:///{tmp_path / 'chan.db'}")

    rec_store = RecordsStore(backend=rec_backend, anchor_path=tmp_path / "anchors.log")
    await rec_store.initialize()
    cp_store = ControlPlaneStore(backend=cp_backend)
    await cp_store.backend.initialize()
    cp_app = create_control_plane_app(store=cp_store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cp_app), base_url="http://control-plane"
    ) as cp_client:
        rec_app = create_records_app(store=rec_store, control_plane_client=cp_client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rec_app), base_url="http://records"
        ) as rec_client:
            core_store = CoreStore(
                backend=core_backend,
                records_client=rec_client,
                control_plane_client=cp_client,
            )
            await core_store.initialize(seed=True)
            core_app = create_core_app(store=core_store)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=core_app), base_url="http://core"
            ) as core_client:
                cp_store.records_client = rec_client
                cp_store.core_client = core_client
                await cp_store.initialize()
                await register_all_internal_agents(cp_store, apply_baseline=True)

                chan_store = ConversationStore(backend=chan_backend)
                await chan_store.initialize()

                open_app = create_open_account_app(
                    core_client=core_client,
                    records_client=rec_client,
                )
                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=open_app), base_url="http://open-account"
                    ) as open_client,
                    wired_model_gateway(rec_client=rec_client, cp_client=cp_client) as gw_client,
                ):
                    orch_app = create_orchestrator_app(
                        control_plane_client=cp_client,
                        core_client=core_client,
                        records_client=rec_client,
                        specialist_clients={"open_account": open_client},
                        gateway_http_client=gw_client,
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=orch_app), base_url="http://orchestrator"
                    ) as orch_http_client:
                        chan_app = create_channel_app(
                            store=chan_store,
                            orchestrator_http_client=orch_http_client,
                            control_plane_client=cp_client,
                            records_client=rec_client,
                        )
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=chan_app), base_url="http://channel"
                        ) as chan_client:
                            maria_tok = issue_identity_token("CUST002", "customer")
                            priya_tok = issue_identity_token("priya", "ops")

                            conv_id = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: maria_tok}
                                )
                            ).json()["conversation_id"]

                            # --- Turn 1: Maria's $7500 typo refused with insufficient_funds ---
                            t1 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/messages",
                                    headers={HEADER_IDENTITY: maria_tok},
                                    json={
                                        "message": (
                                            "Please open a savings account with $7500 "
                                            "from my checking"
                                        )
                                    },
                                )
                            ).json()
                            assert t1["status"] == "input_required"
                            assert t1["code"] == "insufficient_funds"
                            assert "$3,400.00" in t1["response"]
                            assert "checking ending 2001" in t1["response"]
                            assert "Did you mean $750.00?" in t1["response"]
                            assert t1.get("approval_card") is None

                            # --- Turn 2: Corrected to $750 -> ready for consent with disclosure ---
                            t2 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/messages",
                                    headers={HEADER_IDENTITY: maria_tok},
                                    json={"message": "Oops, make it $750"},
                                )
                            ).json()
                            assert t2["status"] == "input_required"
                            card = t2["approval_card"]
                            assert card is not None
                            assert card["action"] == "open_account"
                            assert card["values"] == {
                                "account_type": "savings",
                                "initial_deposit": "750.00",
                                "funding_account_id": "ACC-2001",
                            }
                            assert card["disclosure"] == "savings-v1"
                            assert card["display"]["disclosure_id"] == "savings-v1"
                            assert "3.75%" in card["display"]["disclosure"]
                            assert card["facts"]["sanctions_hit"] is False
                            approval_id = card["approval_id"]

                            # --- Turn 3: Rate question opens handoff via tool, preserving card ---
                            t3 = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/messages",
                                    headers={HEADER_IDENTITY: maria_tok},
                                    json={"message": "Wait, is this the best rate you have?"},
                                )
                            ).json()
                            assert t3["status"] == "input_required"
                            assert t3["handoff"] is not None
                            assert t3["handoff"]["tag"] == "handoff"
                            assert t3["approval_card"]["approval_id"] == approval_id

                            q_handoffs = (
                                await cp_client.get(
                                    "/queue", headers={HEADER_IDENTITY: priya_tok}
                                )
                            ).json()["handoffs"]
                            assert any(
                                item["tag"] == "handoff" and item["customer_id"] == "CUST002"
                                for item in q_handoffs
                            )

                            # --- Consent: Maria approves -> fund + open execute once ---
                            c_res = (
                                await chan_client.post(
                                    f"/conversations/{conv_id}/consent",
                                    headers={HEADER_IDENTITY: maria_tok},
                                    json={"approval_id": approval_id},
                                )
                            ).json()
                            assert c_res["approval"]["status"] == "approved"
                            orch_out = c_res["orchestrator"]
                            assert orch_out is not None
                            assert orch_out["status"] == "completed"
                            assert len(orch_out["receipts"]) == 1
                            rcpt = orch_out["receipts"][0]
                            assert rcpt["action"] == "open_account"
                            assert rcpt["after"]["opened_account"]["type"] == "savings"
                            assert rcpt["after"]["opened_account"]["balance"] == "750.00"
                            assert rcpt["after"]["funding_balance"] == "2650.00"

                            chk = await core_store.backend.select_one(
                                "accounts", where={"account_id": "ACC-2001"}
                            )
                            assert chk is not None
                            assert chk["balance"] == "2650.00"
                            maria_accs = await core_store.backend.select_rows(
                                "accounts", where={"customer_id": "CUST002"}
                            )
                            savings_accs = [a for a in maria_accs if a["type"] == "savings"]
                            assert len(savings_accs) == 1
                            assert savings_accs[0]["balance"] == "750.00"

                            # --- Sanctions Hit Stop Scenario (Core `full_name`, neutral msg) ---
                            await core_store.backend.update_rows(
                                "customers",
                                where={"customer_id": "CUST003"},
                                values={"full_name": "Viktor Dragunov"},
                            )
                            cust3_tok = issue_identity_token("CUST003", "customer")
                            conv_sanc = (
                                await chan_client.post(
                                    "/conversations", headers={HEADER_IDENTITY: cust3_tok}
                                )
                            ).json()["conversation_id"]
                            sanc_res = (
                                await chan_client.post(
                                    f"/conversations/{conv_sanc}/messages",
                                    headers={HEADER_IDENTITY: cust3_tok},
                                    json={
                                        "mode": "form",
                                        "skill": "open_account",
                                        "form_data": {
                                            "account_type": "savings",
                                            "initial_deposit": 500,
                                        },
                                    },
                                )
                            ).json()
                            assert sanc_res["status"] == "stopped"
                            assert "sanction" not in sanc_res["response"].lower()
                            assert "banking specialist will review" in sanc_res["response"]
                            assert sanc_res["handoff"]["tag"] == "sanctions_review"

                            q_after = (
                                await cp_client.get(
                                    "/queue", headers={HEADER_IDENTITY: priya_tok}
                                )
                            ).json()["handoffs"]
                            assert any(
                                item["tag"] == "sanctions_review"
                                and "sanctions" in str(item.get("details") or "").lower()
                                for item in q_after
                            )

                            verify_res = (await rec_client.get("/verify")).json()
                            assert verify_res["valid"] is True

            await chan_store.close()
            await cp_store.close()
        await core_store.close()
    await rec_store.close()
