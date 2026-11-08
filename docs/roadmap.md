# Build Plan & Pass Tracker

Execution tracker for the Springfield Savings governed servicing rebuild. See [Story](../design/story.md) for the narrative specification, [Build Plan](../design/build-plan.md) for contracts and architecture, and [DECISIONS.md](../DECISIONS.md) for architectural decision records (`ADR-001` through `ADR-010`).

## Pass Overview

| Pass | Scope | Status |
| :--- | :--- | :--- |
| **Day-1 Spike** | Verify ADK `LiteLlm` → LiteLLM proxy → Gemini thought-signature preservation across a 3-step tool chain and follow-up turn; record `ADR-006` | **Complete** |
| **Pass A** | Regression harness (`P1–P10`, `C1–C2`), durable validation fixes (`P6`, `P7`, `C1`), dependency lockfile (`uv.lock`), full Ruff (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`) + `mypy`, dead-code cleanup | **Complete** |
| **Pass B (Steps 1–4)** | Contracts & keys (`bank/common`, `scripts/gen_keys.py`, `config/`), signed hash-chained ledger (`bank/records`), policy/catalog/OTP/approvals (`bank/control_plane`), and core banking (`bank/core`) with parameterized `InMemoryBackend` + `SqlBackend` parity tests | **Complete** |
| **Pass B (Steps 5–10)** | Outbound guard (`bank/egress`), model gateway (`model_gateway`), UC3 specialists (`specialists/{address_change,mail_hold,close_account}`), orchestrator (`bank/orchestrator`), channel gateway (`bank/channel`), and UC3 end-to-end + `P1–P10`/`C1–C2` green | **Next (`PASS: B (from step 5)`)** |
| **Pass C** | Use Case 1 (TypeScript vendor Card Freeze over egress guard), Use Case 2 (multi-turn Open Savings Account with sanctions & disclosure), and catalog governance UI | **Planned** |
| **Pass D** | Trust & human-error scenes, auditor's `check_records.py` completeness & tamper check, consolidated documentation, and scripted Playwright screenshot regeneration | **Planned** |

---

## Detailed Exit Criteria (Build Plan §8)

### Day-1 Spike — Model Gateway & Thought Signatures (`Complete`)

- [x] Run `scripts/spike_thought_signatures.py`: ADK `LiteLlm` → LiteLLM proxy → live `gemini-3.8-flash` on the Gemini platform with a 3-step tool chain in Turn 1 and a follow-up Turn 2.
- [x] Confirm whether Gemini 3.x `thought_signature` tokens survive the OpenAI-compatible path (`provider_specific_fields.thought_signature` / `extra_content.google.thought_signature`) without HTTP `400 INVALID_ARGUMENT`.
- [x] Record the result and selected gateway path as `ADR-006` in [DECISIONS.md](../DECISIONS.md) (`OpenAI-compatible path`).

### Pass A — Regression Harness & Hygiene (`Complete`)

- [x] Port the review probe into `tests/regression/_probe_reference.py` and implement `tests/regression/test_review_defects.py` with one test per row of the `P1–P10` / `C1–C2` table in [Build Plan §7](../design/build-plan.md).
- [x] Apply fixes that survive the redesign:
  - `Decimal` money on `Account.balance` and `new_account` validation, refusing `NaN`, `Infinity`, negative values, and booleans (`P7` passing).
  - Default `USPS_BASE_URL` to `https://apis.usps.com` and refuse street-only lookups locally before any HTTP call unless `(city and state) or zip_code` is present (`C1` passing).
  - Verify account existence and customer ownership against `config/customers.yaml` in `close_account` (`P6` passing).
- [x] Mark `P1–P5`, `P8–P10`, and `C2` with `@pytest.mark.xfail(strict=True, reason="... Fixed in Pass B.")`.
- [x] Update `pyproject.toml` and `ui/package.json`, commit `uv.lock`, enable full Ruff (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`) and `mypy`, and remove dead `storage.py`, `adapters/`, and hollow storage-only tests while keeping `docs/images/*.png` until Pass D.
- [x] Update the status table in [README.md](../README.md) so readers see what is implemented vs. scheduled for Pass B–D.

### Pass B — Spine + Use Case 3 ("I'm Moving" Compound Request) (`In Progress — Checkpoint after Step 4`)

- [x] **Pre-Pass B Checks**: Fix `ui/package.json` lockfile drift (`jose` / `bcryptjs` deferred to Pass C), update `ADR-006` (`orchestrator` & `address_change`, `bank/common/llm.py`), and verify `google-adk 2.14.0` APIs (`Workflow`/`FunctionNode`, `Runner(..., state_delta=...)`, `LiteLlm`, `to_a2a()`) in `ADR-008`.
- [x] **Step 1 — `bank/common` + `scripts/gen_keys.py` + `config/`**: Ed25519 identity & approval JWS (`identity.py`, `approval.py`), canonical JSON & HMAC (`canonical.py`), `Decimal` money (`money.py`), servicing protocol & signed Agent Cards (`servicing.py`), dialect-agnostic `StorageBackend` (`store.py`, zero `sqlalchemy.orm`), `ServicingAgentExecutor` (`a2a_server.py`), and shared `LiteLlm` helper (`llm.py`).
- [x] **Step 2 — `bank/records` (`:8010`)**: Append-only signed & hash-chained ledger (`chain.py`, `store.py`, `server.py`), write-once `anchors.log` (`anchor.py`), 90-day prompt retention purge (`retention.py`), role-scoped visibility (`ops` vs. `risk`/`auditor`), and zero `PUT`/`PATCH`/`DELETE` routes.
- [x] **Step 3 — `bank/control_plane` (`:8000`)**: Declarative `config/policy.yaml` decision table (`policy.py`), persistent catalog with vendor JWS check, `broad_personal_data` detection, COO send-back/second approval, and kill switch (`catalog.py`), 6-digit one-time codes with 3-attempt lockout and 10-minute reuse window (`otp.py`), single-use approval token issuance (`approvals.py`), and staff call-back gate (`queue.py`).
- [x] **Step 4 — `bank/core` (`:8020`)**: Seeded customers/accounts/cards (`store.py`, `seed.py`), opaque session-scoped account handles (`handles.py`), dual-header auth + local Ed25519 approval token JWS verification (`auth.py`), and single-use `jti` + `(jti, step)` multi-step idempotent banking mutations (`rules.py`, `server.py`).
- [ ] **Step 5 — `bank/egress` (`:8030`)**: Outbound allowlist (`config/egress.yaml`), USPS fake/live forwarder, vendor card-token-only payload validator, and `outside_calls` logging.
- [ ] **Step 6 — `model_gateway` (`:4000`)**: LiteLLM config + `hooks.py` for per-agent keys, PAN/account masking, `scripted` offline provider, and `POST /model-calls` record posting.
- [ ] **Step 7 — UC3 Specialists**: Rebuild `specialists/address_change` (`:8201`, ADK `LlmAgent`), `specialists/mail_hold` (`:8202`, plain Python), and `specialists/close_account` (`:8204`, ADK `Workflow` + `FunctionNode`: `transfer_balance` → `close_account` → `cancel_debit_card`).
- [ ] **Step 8 — `bank/orchestrator` (`:8100`)**: `plan_order` step queue (`address_change → mail_hold → close_account`), account handle substitution, 10-minute step-up reuse window, and `prepare → approve → execute` state machine.
- [ ] **Step 9 — `bank/channel` (`:8300`) + Minimal UI Wiring**: Ed25519 identity token verification, conversation persistence, and minimal UC3 Web UI proxy wiring.
- [ ] **Step 10 — Regression & Scenario Verification**: Remove `@pytest.mark.xfail` from `P1–P5`, `P8–P10`, and `C2` in `tests/regression/test_review_defects.py`; all 12 regression tests and `tests/scenarios/test_uc3_moving.py` pass offline.

### Pass C — Use Case 1, Use Case 2 & Catalog Governance (`Planned`)

- [ ] Build `vendor/card_services` (`:8401`, TypeScript + `@a2a-js/sdk` + Express, signed Agent Cards v1.0 and v2.0).
- [ ] Rebuild `specialists/open_account` (`:8203`, LangGraph `StateGraph`: `check_eligibility` → `screen_sanctions` → `verify_funding` → `open_account`, `MemorySaver` checkpointer, `$25,000` staff-review threshold).
- [ ] Wire catalog governance end-to-end with `bank/egress` and `bank/orchestrator` (kill switch turning in-flight calls into `agent_suspended` handoffs).
- [ ] Update `ui/` with Next.js BFF login (`jose` + `bcryptjs`) and the three-pane staff console (Priya's Approvals, Handoffs, and Dana's Agent Catalog).
- [ ] `tests/scenarios/test_uc1_card_freeze.py`, `tests/scenarios/test_uc2_open_savings.py`, and `tests/scenarios/test_scene_b_vendor_v2.py` pass offline.

### Pass D — Trust Scenes, Auditor Check, Docs & Screenshots (`Planned`)

- [ ] Implement `scripts/check_records.py` (chain & signature verification, anchor check, model call reconciliation, approval token cross-check, egress check) and `tests/scenarios/test_scene_a_attack.py` + `tests/scenarios/test_scene_d_audit.py`.
- [ ] Consolidate `docs/` into four focused documents (`docs/architecture.md`, `docs/demo-guide.md`, `docs/adding-agents.md`, `docs/roadmap.md`) and update `cloudbuild.yaml` (`ruff`, `mypy`, `pytest`, `vendor/card_services` build/test, `ui` lint/build).
- [ ] Regenerate `docs/images/*.png` from the live app via Playwright (`scripts/capture_screenshots.py`) and verify zero hygiene or link errors.
