# Build Plan & Pass Tracker

Execution tracker for the Springfield Savings governed servicing rebuild. See [Story](../design/story.md) for the narrative specification, [Build Plan](../design/build-plan.md) for contracts and architecture, and [DECISIONS.md](../DECISIONS.md) for architectural decision records (`ADR-001` through `ADR-012`).

## Pass Overview

| Pass | Scope | Status |
| :--- | :--- | :--- |
| **Day-1 Spike** | Verify ADK `LiteLlm` → LiteLLM proxy → Gemini thought-signature preservation across a 3-step tool chain and follow-up turn (`ADR-006`) | **Complete** |
| **Pass A** | Regression harness (`P1–P10`, `C1–C2`), durable `Decimal`/USPS/ownership fixes, `uv.lock`, full Ruff + `mypy`, dead-code cleanup | **Complete** |
| **Pass B** | Contracts & random `0600` keys (`bank/common`), signed ledger (`bank/records`), policy/catalog/OTP/approvals (`bank/control_plane`), Core banking (`bank/core`), Channel, Orchestrator, UC3 specialists, `model_gateway`, Next.js BFF (`ui/`), and Docker network zones | **Complete** |
| **Pass C** | Outbound guard (`bank/egress`), TypeScript vendor Card Freeze (`vendor/card_services`), LangGraph `open_account`, and `/staff/catalog` four-eyes governance UI | **Complete** |
| **Pass D** | Trust scenes (`A`, `D`, fraud/sanctions stops), `scripts/auditor_check.py` + daily anchors + `/staff/auditor` scorecard, Cloud Build compose E2E job, five-doc suite + `test_doc_contract.py`, and Playwright screenshots + `demo.gif` | **Complete** |
| **Pass E1** | Real HTTP controls (`bank/common/clients/`, `ADR-012`), ASGI HTTP test wiring, fail-closed policy/catalog/auth/OTP/core/egress/revocation/sanctions checks, signed multi-table auditor, and customer ID pseudonymization | **Complete** |
| **Pass E2** | Unforgeable four-eyes, fail-closed callers, split transaction protocol & SQLite `BEGIN IMMEDIATE` concurrency, narrowed service keys, server-stamped versions/signed purge/redacted OTP notices, 24h mounted anchors & egress-routed auditor, single LiteLLM proxy model door, G6 live run ([`live-run-2026-11-09.md`](evidence/live-run-2026-11-09.md)), and Docker isolation | **Complete** |
| **Pass E3** | Close the gaps from the E2 review: BFF-only login, deployer-signed catalog baseline (`catalog_baseline_approved`), external phone simulator via egress for second-factor OTP, side-effect-free LiteLLM model door with per-call metadata & strict route/stream guards, route-scoped egress keys, separate read-only anchor volume for `records`, closed client pools, and falsifiable regression tests | **Complete** |
| **Pass E4** | Make the code worth copying: idiomatic module boundaries, self-documenting contracts, zero boilerplate or redundant wrappers, and reference-grade clarity across `bank/`, `specialists/`, `model_gateway/`, and `ui/` | **Complete** |
| **Pass F** | Polish story, customer language, docs, and visuals: story-first `README.md`, plain customer wording without internal IDs or raw field names, expanded `test_doc_contract.py` verified against code, recaptured Playwright screenshots, and a `60–90 s` `demo.gif` | **Complete** |

---

## Detailed Exit Criteria (Build Plan §8)

### Completed Baseline (`Day-1 Spike` through `Pass E2`)

- [x] **Day-1 Spike & Pass A**: Thought-signature round-trip (`ADR-006`), `P1–P10`/`C1–C2` regression suite, `Decimal` money rules, USPS local validation, and locked `uv.lock` + Ruff + `mypy`.
- [x] **Pass B–D**: All 13 services across ADK, LangGraph, Python, TypeScript, LiteLLM Proxy, and Next.js 16; `internal: true` Docker network isolation; UC1–UC3 + Trust Scenes A–D; five-doc suite; and `auditor_check.py`.
- [x] **Pass E1 (`ADR-012`)**: Shared pooled HTTP clients (`bank/common/clients/`), fail-closed policy/catalog/auth/OTP/core/egress/revocation/sanctions enforcement, signed `events`/`model_calls`/`outside_calls`/`agent_calls`/`notices`, and HMAC customer pseudonymization.
- [x] **Pass E2**:
  - **Part 1**: Four-eyes review enforcement, fail-closed `ServiceClientError` propagation, split `StorageBackend`/`StorageTransaction` with SQLite `BEGIN IMMEDIATE` multi-process safety, per-writer event ownership, server-stamped `versions`, signed `retention_purges`, per-request OTP reuse window, Core-derived `sanctions_hit`, `< 24h` anchor freshness, egress-routed vendor reconciliation, and lifespan connection pools.
  - **Part 2**: Unified `build_litellm_model` -> real LiteLLM proxy (`model_gateway/config.yaml`) for both Orchestrator and Address Change, Gateway-derived version stamps, real subprocess proxy integration test, and live `gemini-3.8-flash` verification ([`docs/evidence/live-run-2026-11-09.md`](evidence/live-run-2026-11-09.md)).
  - **Part 3 & 4**: Host port restricted to `127.0.0.1:3000`, least-privilege `tools` container, positive-control network isolation script, `scripts/ci/*.sh` Cloud Build scripts, and `auditor_check.main_async` fix.

### Pass E3: Close the Gaps from the E2 Review (`Complete`)

- [x] **Part 1 (Identity, Deployer Baseline & External Phone Simulator)**: Remove `/api/session`, cookie auth, `ui.yaml` private key copy, and `seed_catalog_approval` from Control Plane; add `deployer` Ed25519 baseline manifest signing (`catalog_baseline_approved`) with separate auditor reporting; route OTP codes through `egress` to an external phone simulator (`vendor/phone_simulator`) with its own device login.
- [x] **Part 2 (Clean Model Door)**: Remove import-time side effects, `gcloud` subprocesses, and `VertexBase` monkeypatching from `model_gateway/custom_auth.py`; pass per-call LiteLLM metadata safely under concurrency; fail at startup when `FS_MODEL_GATEWAY_URL` is missing; restrict proxy routes to `/v1/chat/completions` + health with `stream=true`, docs, OpenAPI, and UI disabled; load one YAML script per agent once.
- [x] **Part 3 (Remaining Correctness, Local Gate)**: Scope egress destinations per route, fail closed (`503`) on `records` revocation lookup errors, isolate anchor writing from `records` via a dedicated anchor writer key and read-only mount, use valid handoff tags on partial card-cancel failures, propagate swallowed errors, close all client pools, fix non-falsifiable tests, remove test hooks from production code, and make auditor vendor checks catalog-driven.
- [x] **Cloud Build `compose-e2e` Green Run**: Add `LITELLM_LOCAL_MODEL_COST_MAP=True` to `docker/common.env`, `scripts/run_all.sh`, `scripts/capture_screenshots.py`, and `.env.example`, enforce baseline replay guard, egress-only vendor reconciliation, and fail-closed revocation at `records` startup, and verify 4/4 green in Cloud Build.

### Pass E4: Make the Code Worth Copying (`Complete`)

- [x] **Part 1 (Residual Fixes)**: Offline LiteLLM cost map (`LITELLM_LOCAL_MODEL_COST_MAP=True`), baseline replay guard (`verify_and_apply_baseline` refuses suspended or modified/four-eyes rows), egress-only catalog-driven vendor reconciliation (`card_vendor_credential` restricted to `egress` and `card_vendor`), and fail-closed `records` startup revocation check.
- [x] **Part 2 (Structural Refactoring)**: Split `create_*_app` factories into focused `APIRouter` modules with shared `bank/common/http_auth.py` (`<= 73` lines per factory); replace untyped orchestrator phase dicts with Pydantic `StepOutcome` / `ExecutionPlan` models (`0` `dict[str, Any]` returns and `<= 88` lines per function in `bank/orchestrator/`); extract `run_gated_mutation()` and split `bank/core/rules.py` by aggregate (`<= 373` lines per module, `<= 86` lines per function); consolidate `BaseServiceClient` with cached PEM/YAML keys; split `evaluate_audit_bundle` into 8 typed check functions (`< 70` lines each) with `AuditEventCreate.type: AuditEventType`; enable `strict = true` for `bank.*` in `pyproject.toml`; and reorganize pass-named tests into topic-named `tests/security/test_*.py` modules (`<= 650` lines each) sharing one ASGI stack fixture in `tests/conftest.py`.

### Pass F: Story-First Docs, Customer Language & Visual Polish (`Complete`)

- [x] Rewrite `README.md` to lead with the Springfield Savings story and a **Colorful Swiss Closed-Loop** hero architecture SVG (`docs/assets/architecture_card.svg`), replace leaked internal IDs/tokens/field names in customer templates and UI screens with plain banking wording, enforce relative future mail-hold dates (`past_start_date` refusal), open real `handoff` records on UC2 rate questions while rendering full `savings-v1` disclosure terms, expand `tests/docs/test_doc_contract.py` against live code/config, and recapture 10 Playwright `1280x800` screenshots (`01`–`10`) plus a captioned `60–90 s` `docs/images/demo.gif`.

### Post-Pass F: Harness, Caching & Hygiene Candidates (`Deferred: google/adk-recipes`)

- [ ] **Session-Safe Guardrails & Child HITL Markers ([`bank/orchestrator/`](../bank/orchestrator/agent.py), [`specialists/address_change/`](../specialists/address_change/agent.py)):** Overwrite blocked inputs via `on_user_message_callback` tombstones so rejected turns do not remain in `session.events`; add reset-per-turn halt guards and explicit `PAUSED:` child markers (keep `ServicingAgentExecutor`; do not switch to stock ADK `to_a2a()`).
- [ ] **Prefix-Cache Discipline & Routing ([`bank/orchestrator/toolset.py`](../bank/orchestrator/toolset.py), [`bank/common/llm.py`](../bank/common/llm.py)):** Evaluate `static_instruction=` + trailing reminders if system text grows toward Gemini's `4,096`–`6,144` token cache floor, plus `DispatchingLlm` per-turn routing.
- [ ] **CI & Drift Hygiene ([`.env.example`](../.env.example)):** Add AST `.env.example` drift check (`check_env_vars` pattern), zero-metric silent-pass assertions in eval/scenario gates, and `ty` / `[tool.uv]` version pinning.
- [ ] **Test isolation ([`tests/security/test_model_gateway_proxy.py`](../tests/security/test_model_gateway_proxy.py)):** `test_address_change_calls_gateway_over_http_and_versions_come_from_model_calls` fails when run alone (`'refused' == 'input_required'`; the proxy builds its deployment from the test's `FS_MODEL_UPSTREAM=bogus/...`) and passes only in the full suite. Make it independent of test order.
