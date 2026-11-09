# Build Plan & Pass Tracker

Execution tracker for the Springfield Savings governed servicing rebuild. See [Story](../design/story.md) for the narrative specification, [Build Plan](../design/build-plan.md) for contracts and architecture, and [DECISIONS.md](../DECISIONS.md) for architectural decision records (`ADR-001` through `ADR-010`).

## Pass Overview

| Pass | Scope | Status |
| :--- | :--- | :--- |
| **Day-1 Spike** | Verify ADK `LiteLlm` → LiteLLM proxy → Gemini thought-signature preservation across a 3-step tool chain and follow-up turn; record `ADR-006` | **Complete** |
| **Pass A** | Regression harness (`P1–P10`, `C1–C2`), durable validation fixes (`P6`, `P7`, `C1`), dependency lockfile (`uv.lock`), full Ruff (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`) + `mypy`, dead-code cleanup | **Complete** |
| **Pass B (Steps 1–4)** | Contracts & random `0600` keys (`bank/common`, `scripts/gen_keys.py`, `config/`), signed hash-chained ledger (`bank/records`), policy/catalog/OTP/approvals (`bank/control_plane`), and core banking (`bank/core`) with parameterized `InMemoryBackend` + `SqlBackend` parity tests | **Complete** |
| **Pass B (Steps 5–8)** | Channel service (`bank/channel`), orchestrator (`bank/orchestrator`), UC3 specialists (`specialists/{address_change,mail_hold,close_account}`), model gateway (`model_gateway`), in-process `tests/scenarios/test_uc3_moving.py`, and all 12 `P1–P10`/`C1–C2` regression tests retargeted at `bank/` + `specialists/` | **Complete** |
| **Pass B (Steps 9–10)** | Next.js BFF signing Ed25519 identity tokens (`jose` + `bcryptjs`), approval card, OTP code entry, phone/mail panels, Priya's call-back gate (`ui/`), `docker-compose.yaml` networks v1, `scripts/run_all.sh` switched to the new stack, and legacy `agents/` removed | **Complete** |
| **Pass C** | Outbound guard (`bank/egress`), Use Case 1 (TypeScript vendor Card Freeze over egress guard), Use Case 2 (multi-turn Open Savings Account with sanctions & disclosure), and catalog governance UI (`/staff/catalog` + Trust Scene B) | **Complete** |
| **Pass D** | Trust & human-error scenes (`Trust A`, `Trust D`), auditor's `auditor_check.py` completeness & tamper check, consolidated documentation, and scripted Playwright screenshot regeneration | **Next (`PASS: D`)** |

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

### Pass B — Spine + Use Case 3 ("I'm Moving" Compound Request) (`Complete`)

- [x] **Pre-Pass B Checks**: Fix `ui/package.json` lockfile drift (`jose` / `bcryptjs` deferred to Step 9), update `ADR-006` (`orchestrator` & `address_change`, `bank/common/llm.py`), and verify `google-adk 2.14.0` APIs (`Workflow`/`FunctionNode`, `Runner(..., state_delta=...)`, `LiteLlm`, `to_a2a()`) in `ADR-008`.
- [x] **Step 1 — `bank/common` + `scripts/gen_keys.py` + `config/`**: Random Ed25519 & `secrets.token_urlsafe(32)` key generation written `0600` to `secrets/` with fail-closed `MissingKeyMaterialError` loaders (`keys.py`), Ed25519 identity & approval JWS (`identity.py`, `approval.py`), canonical JSON & HMAC (`canonical.py`), `Decimal` money (`money.py`), servicing protocol & signed Agent Cards (`servicing.py`), dialect-agnostic `StorageBackend` (`store.py`, zero `sqlalchemy.orm`), `ServicingAgentExecutor` (`a2a_server.py`), and shared `LiteLlm` helper (`llm.py`).
- [x] **Step 2 — `bank/records` (`:8400`)**: Append-only signed & hash-chained ledger (`chain.py`, `store.py`, `server.py`), write-once `anchors.log` (`anchor.py`), 90-day prompt retention purge (`retention.py`), role-scoped visibility (`ops` vs. `risk`/`auditor`), and zero `PUT`/`PATCH`/`DELETE` routes.
- [x] **Step 3 — `bank/control_plane` (`:8000`)**: Declarative `config/policy.yaml` decision table (`policy.py`), persistent catalog with vendor JWS check, `broad_personal_data` detection, COO send-back/second approval, and kill switch (`catalog.py`), 6-digit one-time codes with 3-attempt lockout and 10-minute reuse window (`otp.py`), single-use approval token issuance (`approvals.py`), and staff call-back gate (`queue.py`).
- [x] **Step 4 — `bank/core` (`:8500`)**: Seeded customers/accounts/cards (`store.py`, `seed.py`), opaque session-scoped account handles (`handles.py`), dual-header auth + local Ed25519 approval token JWS verification (`auth.py`), and single-use `jti` + `(jti, step)` multi-step idempotent banking mutations (`rules.py`, `server.py`).
- [x] **Step 5 — `bank/channel` (`:8300`)**: `ConversationStore` on `StorageBackend` with 30-minute idle TTL and `customer_id` ownership verification (`conversations.py`), A2A `OrchestratorClient` forwarding `fs.*` metadata (`orchestrator_client.py`), and FastAPI routes for messages, updates, consent, OTP verification, and handoffs (`server.py`).
- [x] **Step 6 — `bank/orchestrator` (`:8100`)**: `ServicingToolset(BaseToolset)` generating identity-free dynamic `FunctionTool`s with per-customer `Literal` account/card handles + `find_account` (`toolset.py`), `plan_order` step queue (`address_change → mail_hold → close_account`) with 10-minute OTP reuse window and `prepare → approve → execute` dispatcher (`dispatch.py`, `executor.py`), deterministic response templates (`templates.py`), and ADK `LlmAgent` factory (`agent.py`, `server.py`).
- [x] **Step 7 — Three UC3 Specialists (`specialists/`, all on `ServicingAgentExecutor` with explicit `x-fs-idempotency-step`)**:
  - `specialists/address_change` (`:8201`, ADK `LlmAgent` with `check_address`, `propose_change`, `submit_change` + `FixtureVerifier`/`UspsVerifier`).
  - `specialists/mail_hold` (`:8202`, plain Python `service.py` + `server.py`, 1–90 day validation).
  - `specialists/close_account` (`:8204`, ADK `Workflow` + `FunctionNode`: `verify_token → transfer_balance → close_account → cancel_debit_card` with transfer reversal compensation if `close` fails).
- [x] **Step 8 — `model_gateway` (`:4000`) & In-Process UC3 + Retargeted Regressions**: LiteLLM `config.yaml`, static per-agent keys & catalog revocation check (`custom_auth.py`), PAN/account/`CUST*` masking (`masking.py`), `POST /model-calls` logger (`records_logger.py`), offline `scripted` provider (`scripted.py`, `config/scripted_model/uc3.yaml`), `tests/scenarios/test_uc3_moving.py` passing in-process (`memory` + `sqlite`), and all 12 rows (`P1–P10`, `C1–C2`) in `tests/regression/test_review_defects.py` retargeted at `bank/` + `specialists/` with deploy-time registration (`scripts/register_agents.py`).
- [x] **Step 9 — `ui/` BFF & Surfaces**: Added `jose` and `bcryptjs` (`@types/bcryptjs`) with regenerated `ui/package-lock.json`; Next.js BFF (`/api/session`, `/api/channel/[...path]`, `/api/staff/[...path]`) verifying bcrypt hashes in `config/{customers,staff}.yaml` and signing Ed25519 identity tokens (`httpOnly` cookie `fs_identity`); customer chat approval card with consent, 6-digit OTP code entry (tries left + 10-min reuse window), simulated phone & mail panels, and Priya's queue (`/staff/queue`) with the call-back gate (`Approve` disabled with `"Log the call-back first."` until `reached` call-back is logged).
- [x] **Step 10 — Compose Networks v1 & Legacy Removal**: Updated `docker-compose.yaml` to the Build Plan §4 network matrix (`internet` plus `internal: true` networks `front`, `core`, `sp_address`, `sp_mailhold`, `sp_open`, `sp_close`), switched `scripts/run_all.sh` and `Dockerfile` to `bank/` + `specialists/`, and removed legacy `agents/`, `config/identity.yaml`, and legacy `agents.*` root tests.

### Pass C — Use Case 1, Use Case 2 & Catalog Governance (`Complete`)

- [x] **Pre-Pass C Review Fixes (on `0ce4777`)**:
  - Fix 1: Declare `agent_name` and `api_key` as Pydantic fields on `ScriptedGatewayLlm` (`model_gateway/scripted.py`) and narrow `base_url` in `model_gateway/records_logger.py` so `mypy` is clean and custom `agent_name`/`api_key` values are tested.
  - Fix 2: Generate per-service key bundles (`secrets/services/<name>.yaml`) and public keys (`*.ed25519.pub`) in `scripts/gen_keys.py`, mount only least-privilege keys per container in `docker-compose.yaml`, and enforce via `test_compose_secret_mounts_least_privilege`.
  - Fix 3: Remove `auto_approve=True` and `--auto-approve`; replace with explicit seeded approval records (`reviewer="dana"`, `second_approver="coo"`, `card_sha`, `image_digest`) in `catalog_approvals` and the audit trail (`scripts/register_agents.py`); changed card or digest returns to `pending`.
  - Fixes 4 & 5: Reword compose network status in `README.md` to `"Written, not yet run"` and `P6` ownership check to core banking (`bank.core`).
- [x] Build `bank/egress` (`:8030`, outbound allowlist guard, PII field-scope enforcement, `vendor.call_id` correlation, and USPS proxy).
- [x] Build `vendor/card_services` (`:8401`, TypeScript + `@a2a-js/sdk`, signed Agent Cards v1.0 `freeze_card` and v2.0 `replace_card`, `/reconciliation`, `vitest` suite, and Python↔TS contract test `tests/contracts/test_card_vendor_contract.py`).
- [x] Rebuild `specialists/open_account` (`:8203`, LangGraph `StateGraph`: eligibility → sanctions check → disclosure → verify token → fund → open → receipt, `InMemorySaver` checkpoint recovery with `graph.invoke(None, config)` and `(jti, step)` idempotency, `$25,000` staff-review threshold).
- [x] Wire catalog governance end-to-end with `bank/egress`, `bank/orchestrator`, and the staff catalog UI (`/staff/catalog`: pending card diff, per-skill data scope, `broad_personal_data` warning, COO second approval/send-back, and suspension kill switch).
- [x] `tests/scenarios/test_uc1_card_freeze.py`, `tests/scenarios/test_uc2_open_savings.py`, and `tests/scenarios/test_scene_b_vendor_v2.py` pass offline.

### Pass D — Trust Scenes, Auditor Check, Docs & Screenshots (`Next`)

- [ ] Implement `scripts/auditor_check.py` (chain & signature verification, anchor check, model call reconciliation, approval token cross-check, egress check) plus `/staff/audit/[requestId]` and `/staff/auditor`, and `tests/scenarios/test_scene_a_attack.py` + `tests/scenarios/test_scene_d_audit.py`.
- [ ] Consolidate `docs/` into four focused documents (`docs/architecture.md`, `docs/demo-guide.md`, `docs/adding-agents.md`, `docs/roadmap.md`) and update `cloudbuild.yaml` (`ruff`, `mypy`, `pytest`, `vendor/card_services` build/test, `ui` lint/build).
- [ ] Regenerate `docs/images/*.png` from the live app via Playwright (`scripts/screenshots.spec.ts`) and verify zero hygiene or link errors.
