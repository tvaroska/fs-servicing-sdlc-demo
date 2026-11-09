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
| **Pass E2** | Close the gaps from the E1 review (unforgeable four-eyes, fail-closed callers, split transaction protocol & SQLite `BEGIN IMMEDIATE` concurrency, narrowed service keys, server-stamped versions/signed purge/redacted OTP notices/per-request OTP reuse/core-derived sanctions/no fund-after-open, 24h mounted anchors & egress-routed auditor, lifespan connection pools), make the single LiteLLM proxy model door real, and validate Docker/Cloud Build (`3/4` steps + compose E2E through `/anchor` verified in `btv-scratch-01`; `auditor_check.main_async` fixed locally) | **Complete** |
| **Pass E3** | Make the code worth copying: idiomatic module boundaries, self-documenting contracts, zero boilerplate or redundant wrappers, and reference-grade clarity across `bank/`, `specialists/`, `model_gateway/`, and `ui/` | **Planned** |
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

- [x] **Steps 1–4 (`bank/{common,records,control_plane,core}`)**: Random Ed25519 & `0600` key generation (`scripts/gen_keys.py`, `keys.py`), Ed25519 identity & approval JWS (`identity.py`, `approval.py`), canonical JSON & HMAC (`canonical.py`), `Decimal` money (`money.py`), signed Agent Cards (`servicing.py`), dialect-agnostic `StorageBackend` (`store.py`, zero `sqlalchemy.orm`), append-only signed ledger (`bank/records` `:8010`), declarative policy/catalog/OTP/approvals (`bank/control_plane` `:8000`), and seeded Core banking (`bank/core` `:8020`) with single-use `jti` + `(jti, step)` idempotency.
- [x] **Steps 5–10 (`bank/{channel,orchestrator}`, Specialists, `model_gateway`, `ui/`, Compose)**: `ConversationStore`, `ServicingToolset`, `plan_order` step queue, deterministic templates, ADK/Python/ADK-Workflow specialists, LiteLLM masking/auth/logger/scripted provider, Next.js Ed25519 BFF (`ui/` `:3000`), `docker-compose.yaml` network isolation, and all 12 `P1–P10`/`C1–C2` regressions passing.

### Pass C — Use Case 1, Use Case 2 & Catalog Governance (`Complete`)

- [x] Outbound guard (`bank/egress` `:8030`), TypeScript vendor Card Freeze (`vendor/card_services` `:8401`, v1.0 `freeze_card` & v2.0 `replace_card`, Python↔TS contract test), LangGraph `open_account` (`:8203`, sanctions/disclosure/checkpoint resume), `/staff/catalog` governance UI, and `test_uc1_card_freeze.py`, `test_uc2_open_savings.py`, and `test_scene_b_vendor_v2.py` across `memory` and `sqlite`.

### Pass D — Trust Scenes, Auditor Check, Docs & Screenshots (`Complete`)

- [x] **Trust Scenes & Auditor (`test_scene_a_attack.py`, `test_scene_d_audit.py`, `scripts/auditor_check.py`)**: Account-handle miss (`blocked_attempt`), prompt-injection isolation, 3-try OTP lockout (`otp_locked` + alerts + `possible_takeover`), direct Core bypass refusal, `reason="fraud"` stop, version stamping, cross-log reconciliation (`events`, `model_calls`, `outside_calls`, `agent_outbound == agent_inbound`, Core receipts, vendor `/reconciliation`), and daily `anchors.log` verification.
- [x] **Offline Demo, Five-Doc Suite & Screenshots (`scripts/demo.sh`, `cloudbuild.yaml`, `docs/`)**: Real LiteLLM proxy + TypeScript vendor + internal Docker networks, five-doc suite (`README.md`, `governance.md`, `architecture.md`, `demo-guide.md`, `adding-agents.md`) + `test_doc_contract.py`, and scripted Playwright screenshots + `demo.gif`.

### Pass E1 — Make the Controls Real on the Deployed Path (`Complete`)

- [x] **Step 1 — One Transport (`bank/common/clients/`, `ADR-012`)**: Route all cross-service traffic through shared pooled `httpx.AsyncClient` wrappers raising on non-2xx with Pydantic boundary models; run scenarios over `httpx.ASGITransport` across `memory` and `sqlite`.
- [x] **Step 2 — Fail Closed**: Policy stops on non-2xx or unmapped actions; catalog refuses unmapped skills; Control Plane authenticates every route, enforces OTP caller ownership, stores OTP as HMAC with atomic `transaction()` counter, hides OTP codes/tokens from staff, and allowlists Channel proxy paths; Core hashes executed route parameters and enforces `allowed_steps` + `transaction()`; Form path dispatches only to `approved` entries; policy facts come from Core; revocation fails closed; Egress verifies card-token ownership and rebuilds outbound bodies; sanctions screens Core's `full_name` and stops on missing files; CLI tools work without `web_identity.ed25519`.
- [x] **Steps 3–4 — Real Auditor & Zero Demo Fallbacks**: Auditor matches every receipt `approval_jti` to `token_issued` and fails on missing sources; Records binds `actor`/`at`, signs all tables, pseudonymizes customer IDs (`customer_hmac.key`), and restricts raw prompts on `/audit-export`; removed all demo fallbacks, keyword routing, and duplicate routes.

### Pass E2 — Make the Model Door and Docker Real (`Complete`)

- [x] **Part 1 — Close E1 Review Gaps**:
  - Unforgeable four-eyes (`seed_approval` removed, registrar submits `pending` only, any card/digest change resets to `pending`, vendor row never accepts an unsigned card, `register_agents.py` signs in as `dana` then `coo` through real review and second-approval routes).
  - Fail closed at callers (`ServiceClientError` propagates: vendor routing by catalog `kind` only, no empty catalog/handles on error, failed `blocked_attempt` write fails request, failed card cancel returns partial failure with handoff, Core and Control Plane refuse to start without a `records` client, Channel treats missing orchestrator artifact as `"failed"`).
  - Transactions (`InMemoryBackend` rolls back on `BaseException`, split `StorageBackend` and `StorageTransaction` protocols, reject nested `transaction()`, SQLite `BEGIN IMMEDIATE` across processes, real `SqlBackend` multi-connection concurrency tests).
  - Narrowed service keys (Core customer facts/handles require customer `x-fs-identity`, Channel key requires matching customer token for approvals/OTP, Records enforces per-writer event-type ownership, Control Plane and Records check service-key revocation).
  - Records evidence (server-stamped `versions`, signed `retention_purges` table, OTP codes never stored in `records` notice bodies, per-request OTP reuse window, Core-derived `sanctions_hit`, refuse `fund` after `(jti, "open")`).
  - Anchors and Docker auditor (mounted anchor volume, startup + scheduled `/anchor`, `< 24h` anchor freshness required by `auditor_check`, vendor reconciliation fetched through `egress`).
  - Lifespan connection pools (create clients once in app lifespan and close on shutdown; no per-call client pools).
- [x] **Part 2 — One Model Path**: Run both Orchestrator and Address Change exclusively through `model-gateway` (`build_litellm_model` -> real LiteLLM proxy with `scripted` upstream in `model_gateway/litellm_provider.py`), delete `FS_MODEL_PROVIDER` and in-process runtime fakes, stamp versions from the gateway's `model_calls` log, add a real LiteLLM proxy subprocess integration test to the gate, and record G6 live evidence ([`docs/evidence/live-run-2026-11-09.md`](evidence/live-run-2026-11-09.md)).
- [x] **Part 3 & 4 — Docker Path & Cloud Build**: Publish only `ui` on `127.0.0.1:3000`, add the in-network `tools` container with least-privilege secret mounts, add positive controls to network isolation checks, move inline bash from `cloudbuild.yaml` to `scripts/ci/*.sh`, pin `uv:0.12` with `uv sync --locked` everywhere, and mount ADC in `docker-compose.live.yaml` with `FS_MODEL_UPSTREAM`. In `btv-scratch-01` Cloud Build Run 3 (`0f11f391-8d58-45fa-b0b1-8282c78e75ea`), `vendor-checks`, `python-and-contract-checks` (`145 passed`), `ui-checks`, all 4 Docker image builds, 13-container startup, network isolation checks, four-eyes registration, UC1 Form/Chat, vendor reconciliation, Scene A bypass, and `/anchor` passed, before `compose-e2e` failed at `compose_e2e_check.py:380` with `RuntimeError: asyncio.run() cannot be called from a running event loop` (fixed locally via `auditor_check.main_async`; Cloud Build re-run deferred to Pass E3 per the 3-run session cap).

### Pass E3 — Make the Code Worth Copying (`Planned`)

- [ ] Refactor internal modules for reference-grade clarity, cohesive boundaries, and minimal ceremony without changing external HTTP contracts or weakening any security/audit invariant.

### Pass F — Story-First Docs, Customer Language & Visual Polish (`Planned`)

- [ ] Rewrite `README.md` to lead with the Springfield Savings story, replace leaked internal IDs/tokens/field names in customer templates and UI screens with plain banking wording, expand `tests/docs/test_doc_contract.py` against live code/config, and recapture `docs/images/*.png` and `docs/images/demo.gif`.

### Post-Pass F — Harness, Caching & Hygiene Candidates (`Deferred — google/adk-recipes`)

- [ ] **Session-Safe Guardrails & Child HITL Markers ([`bank/orchestrator/`](../bank/orchestrator/agent.py), [`specialists/address_change/`](../specialists/address_change/agent.py)):** Overwrite blocked inputs via `on_user_message_callback` tombstones (`safety-plugins` pattern) so rejected turns do not remain in `session.events`; add reset-per-turn halt guards with one tool-stripped graceful summary turn and explicit `PAUSED:` child markers (keep `ServicingAgentExecutor`; do not switch to stock ADK `to_a2a()`).
- [ ] **Prefix-Cache Discipline & Routing ([`bank/orchestrator/toolset.py`](../bank/orchestrator/toolset.py), [`bank/common/llm.py`](../bank/common/llm.py)):** Prompt constants are static while `ServicingToolset` keeps per-customer handle `Literal[...]` enums dynamic; if system text ever grows toward Gemini's `4,096`–`6,144` token cache floor, move to `static_instruction=` + trailing reminders and evaluate `DispatchingLlm` per-turn routing + canonical-JSON one-time approval hashes.
- [ ] **CI & Drift Hygiene ([`.env.example`](../.env.example)):** Add AST `.env.example` drift check (`check_env_vars` pattern), zero-metric silent-pass assertions in eval/scenario gates, and `ty` / `[tool.uv]` version pinning.
