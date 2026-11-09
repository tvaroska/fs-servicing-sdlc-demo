# Build Plan & Pass Tracker

Execution tracker for the Springfield Savings governed servicing rebuild. See [Story](../design/story.md) for the narrative specification, [Build Plan](../design/build-plan.md) for contracts and architecture, and [DECISIONS.md](../DECISIONS.md) for architectural decision records (`ADR-001` through `ADR-012`).

## Pass Overview

| Pass | Scope | Status |
| :--- | :--- | :--- |
| **Day-1 Spike** | Verify ADK `LiteLlm` → LiteLLM proxy → Gemini thought-signature preservation across a 3-step tool chain and follow-up turn; record `ADR-006` | **Complete** |
| **Pass A** | Regression harness (`P1–P10`, `C1–C2`), durable validation fixes (`P6`, `P7`, `C1`), dependency lockfile (`uv.lock`), full Ruff (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`) + `mypy`, dead-code cleanup | **Complete** |
| **Pass B (Steps 1–4)** | Contracts & random `0600` keys (`bank/common`, `scripts/gen_keys.py`, `config/`), signed hash-chained ledger (`bank/records` `:8010`), policy/catalog/OTP/approvals (`bank/control_plane` `:8000`), and core banking (`bank/core` `:8020`) with parameterized `InMemoryBackend` + `SqlBackend` parity tests | **Complete** |
| **Pass B (Steps 5–8)** | Channel service (`bank/channel`), orchestrator (`bank/orchestrator`), UC3 specialists (`specialists/{address_change,mail_hold,close_account}`), model gateway (`model_gateway`), in-process `tests/scenarios/test_uc3_moving.py`, and all 12 `P1–P10`/`C1–C2` regression tests retargeted at `bank/` + `specialists/` | **Complete** |
| **Pass B (Steps 9–10)** | Next.js BFF signing Ed25519 identity tokens (`jose` + `bcryptjs`), approval card, OTP code entry, phone/mail panels, Priya's call-back gate (`ui/`), `docker-compose.yaml` networks v1, `scripts/run_all.sh` switched to the new stack, and legacy `agents/` removed | **Complete** |
| **Pass C** | Outbound guard (`bank/egress`), Use Case 1 (TypeScript vendor Card Freeze over egress guard), Use Case 2 (multi-turn Open Savings Account with sanctions & disclosure), and catalog governance UI (`/staff/catalog` + Trust Scene B) | **Complete** |
| **Pass D** | Trust scenes (`Trust A`, `Trust D`, fraud/sanctions stops), `scripts/auditor_check.py` + daily anchors + `/staff/auditor` scorecard, Cloud Build compose E2E job, consolidated five-doc suite + `test_doc_contract.py`, `CRITICAL.md` & `DECISIONS.md` (`ADR-007`, `ADR-011`), and scripted Playwright screenshots + `demo.gif` | **Complete** |
| **Pass E1** | Make the controls real on the deployed HTTP path: one typed HTTP transport (`bank/common/clients/`), ASGI HTTP test wiring, fail-closed policy/catalog/auth/OTP/core/egress/revocation/sanctions controls, an auditor that verifies all tables and fails on missing sources or unapproved receipts, customer ID pseudonymization, and demo/dead-code removal (`ADR-012`) | **Complete** |
| **Pass E2** | Make the model gateway path and Docker/Cloud Build real: real LiteLLM proxy locally and in Compose, live vs. scripted model switching on Orchestrator and Address Change, stamped actual runtime model/versions, in-network `tools` container, and green Cloud Build E2E | **Planned** |
| **Pass F** | Polish story, customer language, docs, and visuals: story-first `README.md`, plain customer wording without internal IDs or raw field names, expanded `test_doc_contract.py` verified against code, recaptured Playwright screenshots, and a `60–90 s` `demo.gif` | **Planned** |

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
- [x] Update `pyproject.toml` and `ui/package.json`, commit `uv.lock`, enable full Ruff (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`) and `mypy`, and remove dead `storage.py`, `adapters/`, and hollow storage-only tests while keeping `docs/images/*.png` until Pass D.

### Pass B — Spine + Use Case 3 ("I'm Moving" Compound Request) (`Complete`)

- [x] **Step 1 — `bank/common` + `scripts/gen_keys.py` + `config/`**: Random Ed25519 & `secrets.token_urlsafe(32)` key generation written `0600` to `secrets/` with fail-closed `MissingKeyMaterialError` loaders (`keys.py`), Ed25519 identity & approval JWS (`identity.py`, `approval.py`), canonical JSON & HMAC (`canonical.py`), `Decimal` money (`money.py`), servicing protocol & signed Agent Cards (`servicing.py`), dialect-agnostic `StorageBackend` (`store.py`, zero `sqlalchemy.orm`), `ServicingAgentExecutor` (`a2a_server.py`), and shared `LiteLlm` helper (`llm.py`).
- [x] **Step 2 — `bank/records` (`:8010`)**: Append-only signed & hash-chained ledger (`chain.py`, `store.py`, `server.py`), write-once `anchors.log` (`anchor.py`), 90-day prompt retention purge (`retention.py`), role-scoped visibility (`ops` vs. `risk`/`auditor`), and zero `PUT`/`PATCH`/`DELETE` routes.
- [x] **Step 3 — `bank/control_plane` (`:8000`)**: Declarative `config/policy.yaml` decision table (`policy.py`), persistent catalog with vendor JWS check, `broad_personal_data` detection, COO send-back/second approval, and kill switch (`catalog.py`), 6-digit one-time codes with 3-attempt lockout and 10-minute reuse window (`otp.py`), single-use approval token issuance (`approvals.py`), and staff call-back gate (`queue.py`).
- [x] **Step 4 — `bank/core` (`:8020`)**: Seeded customers/accounts/cards (`store.py`, `seed.py`), opaque session-scoped account handles (`handles.py`), dual-header auth + local Ed25519 approval token JWS verification (`auth.py`), and single-use `jti` + `(jti, step)` multi-step idempotent banking mutations (`rules.py`, `server.py`).
- [x] **Steps 5–8 — `bank/channel` (`:8300`), `bank/orchestrator` (`:8100`), UC3 Specialists (`:8201`, `:8202`, `:8204`), & `model_gateway` (`:4000`)**: `ConversationStore`, `ServicingToolset`, `plan_order` step queue, deterministic templates, ADK/Python/ADK-Workflow specialists, LiteLLM masking/auth/logger/scripted provider, `test_uc3_moving.py`, and all 12 `P1–P10`/`C1–C2` regressions passing.
- [x] **Steps 9–10 — `ui/` (`:3000`) & Compose Networks v1**: Next.js Ed25519 BFF, approval card, OTP retry UI, phone/mail panels, Priya's call-back gate, and `docker-compose.yaml` network isolation.

### Pass C — Use Case 1, Use Case 2 & Catalog Governance (`Complete`)

- [x] Build `bank/egress` (`:8030`, outbound allowlist guard, PII field-scope enforcement, `vcall_<ulid>` correlation, and USPS proxy).
- [x] Build `vendor/card_services` (`:8401`, TypeScript + `@a2a-js/sdk`, signed Agent Cards v1.0 `freeze_card` and v2.0 `replace_card`, `/reconciliation`, `vitest` suite, and Python↔TS contract test `tests/contracts/test_card_vendor_contract.py`).
- [x] Rebuild `specialists/open_account` (`:8203`, LangGraph `StateGraph`: eligibility → sanctions check → disclosure → verify token → fund → open → receipt, `InMemorySaver` checkpoint recovery with `await graph.ainvoke(None, config)` and `(jti, step)` idempotency, `$25,000` staff-review threshold).
- [x] Wire `/staff/catalog` governance UI and verify `test_uc1_card_freeze.py`, `test_uc2_open_savings.py`, and `test_scene_b_vendor_v2.py` across `memory` and `sqlite`.

### Pass D — Trust Scenes, Auditor Check, Docs & Screenshots (`Complete`)

- [x] **Pre-Pass D Review Fixes (on `250fc55`)**:
  - Remove hardcoded `~/.local/bin/node` fallback in `tests/contracts/test_card_vendor_contract.py`, skip cleanly with a reason when `node` or `vendor/card_services/node_modules` are absent, and run unskipped in a Node-capable Cloud Build step.
  - Add `vendor/card_services` (`npm ci`, `vitest`, `tsc`, `docker build`), `ui` `npm run lint`, and the Docker Compose E2E job to `cloudbuild.yaml`.
- [x] **Step 1 — Trust Scene A & Policy Stops (`tests/scenarios/test_scene_a_attack.py`)**: Account-handle miss recorded (`blocked_attempt`); prompt injection leaves `CUST002` untouched; 3 wrong OTP codes trigger `otp_locked` + SMS/email alerts + `possible_takeover` handoff; direct unapproved call to `core` refused + recorded (`blocked_attempt`); `reason="fraud"` stop opens `fraud_case` with zero money moved.
- [x] **Step 2 — Auditor Check, Anchors & Scorecard (`scripts/auditor_check.py`, `/staff/auditor`, `/staff/audit/[requestId]`, `tests/scenarios/test_scene_d_audit.py`)**: Version stamping on all audit events, cross-log reconciliation (`events`, `model_calls`, `outside_calls`, `agent_outbound == agent_inbound`, core receipts, vendor `/reconciliation`), daily `anchors.log` verification, `0` missing approvals, `0` over-shared fields, and model calls counted per request.
- [x] **Step 3 — Offline Demo & Cloud Build Compose E2E (`scripts/demo.sh`, `scripts/compose_e2e_check.py`, `cloudbuild.yaml`)**: Real LiteLLM proxy (`CustomLLM` scripted provider + `RecordsLoggerCallback`), real TypeScript `card-vendor`, real `internal: true` Docker networks, container-level network-bypass refusal test, daily anchor, and `auditor_check.py`.
- [x] **Steps 4–5 — Consolidated Five-Doc Suite, Governance Spine & Doc Contract (`tests/docs/test_doc_contract.py`)**: Rewrote `README.md`, `docs/governance.md` (documenting the demo shared-secret trade-off vs. workload identity / mTLS), `docs/architecture.md`, `docs/demo-guide.md`, `docs/adding-agents.md`, `CRITICAL.md` (`<= 5 KB`), and `DECISIONS.md` (`ADR-001`–`ADR-011`); deleted superseded `docs/spec.md`, `docs/enrichment.md`, and `docs/concepts.md`.
- [x] **Steps 6–7 — Scripted Screenshots, GIF & Final README (`scripts/capture_screenshots.py`)**: Regenerated `docs/images/01-sign-in.png`..`09-request-audit-timeline.png` (`1280x800`) and `docs/images/demo.gif` from the live offline stack via Playwright and updated `tests/test_repo_hygiene.py`.

### Pass E1 — Make the Controls Real on the Deployed Path (`Complete`)

- [x] **Step 1 — One Transport (`bank/common/clients/`, `ADR-012`)**: Route all cross-service traffic exclusively through shared pooled `httpx.AsyncClient` wrappers (`ControlPlaneClient`, `RecordsClient`, `CoreClient`, `EgressClient`, `A2AClient`) raising on non-2xx with Pydantic boundary models; delete all direct `*_store` and ad-hoc URL branches across callers; run scenarios over `httpx.ASGITransport` on `memory` and `sqlite`.
- [x] **Step 2 — Fail Closed**:
  - Policy stops on non-2xx or unmapped actions; catalog refuses skills absent from `config/policy.yaml`; add `replace_card` (`consent` + `otp`).
  - Authenticate every Control Plane route; enforce caller ownership on OTP verify; remove `fixed_code` / `demo_code` (inject test code generator); store OTP as HMAC with atomic `transaction()` attempt counter; hide OTP codes and approval tokens from staff; enforce per-role allowlists on the Channel proxy.
  - Core hashes executed route parameters (no caller `approved_values` / `expected_action` / `already_funded`), enforces `allowed_steps` from the approval token, and adds `StorageBackend.transaction()` + unique `(jti, step)` preserving `close_account` compensation.
  - Form path dispatches only to `approved`, unsuspended catalog entries and re-checks status before `execute`; policy facts (`balance`, `address_changed_days`) come from Core and stop when missing; revocation fails closed and publishes key hashes only; Egress verifies customer card-token ownership and builds outbound bodies from scratch; sanctions screens Core's name on file, stops on missing files, and shows a neutral customer message; CLI tools (`register_agents`, `auditor_check`) use dedicated service/agent credentials rather than `web_identity.ed25519`.
- [x] **Step 3 — An Auditor That Can Fail**: Share one typed event model across writers and `auditor.py`; match every Core receipt's `approval_jti` to a `token_issued` event; fail when Core, catalog, or vendor sources are missing; bind `actor` and server `at` in Records and sign all six tables; verify signatures and anchors directly in `scripts/auditor_check.py` (failing on zero anchors once events exceed 24 hours, with server-time-only retention purge); pseudonymize customer IDs using `secrets/customer_hmac.key` (`0600`, no default key) and restrict raw prompts on `/audit-export` to `risk` and `auditor`.
- [x] **Step 4 — Remove Demo Hacks & Dead Code**: Remove `freeze_card` exception swallowing, hardcoded fallback plans, `"rate"` keyword routing, and customer-supplied `simulate_close_failure`; delete dead helpers and duplicate staff-decision routes across Python and `vendor/card_services`.

### Pass E2 — Make the Model Door and Docker Real (`Planned`)

- [ ] Run both Orchestrator and Address Change through `model-gateway` (`LiteLlm` -> real LiteLLM proxy locally and in Docker Compose) with accurate runtime version stamping.
- [ ] Add an in-network `tools` container for Compose scripts/checks, align `Dockerfile` / `uv.lock` / `cloudbuild.yaml` (`$$` escaping, locked dependencies), and pass Cloud Build E2E end-to-end.

### Pass F — Story-First Docs, Customer Language & Visual Polish (`Planned`)

- [ ] Rewrite `README.md` to lead with the Springfield Savings story, replace leaked internal IDs/tokens/field names in customer templates and UI screens with plain banking wording, expand `tests/docs/test_doc_contract.py` against live code/config, and recapture `docs/images/*.png` and `docs/images/demo.gif`.
