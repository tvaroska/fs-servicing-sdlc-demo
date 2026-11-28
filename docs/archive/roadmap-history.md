# `fs-servicing` - Roadmap Archive

Implemented milestones and completed passes moved from [`../roadmap.md`](../roadmap.md).

## Passes A-F (Governed Servicing Rebuild)

*Archived from [`../roadmap.md`](../roadmap.md) on 2026-11-18.*

### Pass Overview

| Pass | Scope | Status |
| :--- | :--- | :--- |
| **Day-1 Spike** | Verify ADK `LiteLlm` -> LiteLLM proxy -> Gemini thought-signature preservation across a 3-step tool chain and follow-up turn (`ADR-006`) | **Complete** |
| **Pass A** | Regression harness (`P1-P10`, `C1-C2`), durable `Decimal`/USPS/ownership fixes, `uv.lock`, full Ruff + `mypy`, dead-code cleanup | **Complete** |
| **Pass B** | Contracts & random `0600` keys (`bank/common`), signed ledger (`bank/records`), policy/catalog/OTP/approvals (`bank/control_plane`), Core banking (`bank/core`), Channel, Orchestrator, UC3 specialists, `model_gateway`, Next.js BFF (`ui/`), and Docker network zones | **Complete** |
| **Pass C** | Outbound guard (`bank/egress`), TypeScript vendor Card Freeze (`vendor/card_services`), LangGraph `open_account`, and `/staff/catalog` four-eyes governance UI | **Complete** |
| **Pass D** | Trust scenes (`A`, `D`, fraud/sanctions stops), `scripts/auditor_check.py` + daily anchors + `/staff/auditor` scorecard, Cloud Build compose E2E job, five-doc suite + `test_doc_contract.py`, and Playwright screenshots + `demo.gif` | **Complete** |
| **Pass E1** | Real HTTP controls (`bank/common/clients/`, `ADR-012`), ASGI HTTP test wiring, fail-closed policy/catalog/auth/OTP/core/egress/revocation/sanctions checks, signed multi-table auditor, and customer ID pseudonymization | **Complete** |
| **Pass E2** | Unforgeable four-eyes, fail-closed callers, split transaction protocol & SQLite `BEGIN IMMEDIATE` concurrency, narrowed service keys, server-stamped versions/signed purge/redacted OTP notices, 24h mounted anchors & egress-routed auditor, single LiteLLM proxy model door, G6 live run ([`live-run-2026-11-09.md`](../evidence/live-run-2026-11-09.md)), and Docker isolation | **Complete** |
| **Pass E3** | BFF-only login, deployer-signed catalog baseline (`catalog_baseline_approved`), external phone simulator via egress for second-factor OTP, side-effect-free LiteLLM model door with per-call metadata & strict route/stream guards, route-scoped egress keys, separate read-only anchor volume for `records`, closed client pools, and falsifiable regression tests | **Complete** |
| **Pass E4** | Focused `APIRouter` modules with shared `bank/common/http_auth.py`, typed `StepOutcome`/`ExecutionPlan` models, `run_gated_mutation()` in `bank/core/rules.py`, `BaseServiceClient` with cached PEM/YAML keys, 8 typed check functions in `bank/records/auditor.py`, `strict = true` for `bank.*`, and topic-named `tests/security/test_*.py` suites | **Complete** |
| **Pass F** | Story-first `README.md`, contrast `docs/assets/architecture_card.svg`, plain customer wording without internal IDs, relative future mail-hold dates, UC2 `product_question` handoff + full `savings-v1` disclosure, expanded `test_doc_contract.py`, 10 Playwright screenshots (`01`-`10`), and `docs/images/demo.gif` | **Complete** |

### Completed Exit Criteria (`Day-1 Spike` through `Pass F`)

- [x] **Day-1 Spike & Pass A**: Thought-signature round-trip (`ADR-006`), `P1-P10`/`C1-C2` regression suite, `Decimal` money rules, USPS local validation, and locked `uv.lock` + Ruff + `mypy`.
- [x] **Pass B-D**: All 15 containers across ADK, LangGraph, Python, TypeScript, LiteLLM Proxy, Phone Simulator, Anchor Writer, and Next.js 16; `internal: true` Docker network isolation; UC1-UC3 + Trust Scenes A-D; five-doc suite; and `auditor_check.py`.
- [x] **Pass E1 (`ADR-012`)**: Shared pooled HTTP clients (`bank/common/clients/`), fail-closed policy/catalog/auth/OTP/core/egress/revocation/sanctions enforcement, signed `events`/`model_calls`/`outside_calls`/`agent_outbound`/`agent_inbound`/`notices`, and HMAC customer pseudonymization.
- [x] **Pass E2-E4**: Unforgeable four-eyes review, split `StorageBackend`/`StorageTransaction` with SQLite `BEGIN IMMEDIATE` multi-process safety, deployer Ed25519 baseline manifest signing (`catalog_baseline_approved`), external phone simulator (`vendor/phone_simulator`), side-effect-free LiteLLM model door, route-scoped egress keys, isolated read-only anchor volume for `records`, modularized routers, and `mypy` `strict = true` on `bank.*`.
- [x] **Pass F**: Story-first `README.md` (`locked:L1,L2`), rules-in-agent vs. rules-in-code hero SVG (`docs/assets/architecture_card.svg`), plain customer banking wording, live code-checked `tests/docs/test_doc_contract.py`, and Playwright screenshots + `docs/images/demo.gif`.

## Wave 2 R1 and R2 Remediation

*Archived from [`../roadmap.md`](../roadmap.md) on 2026-11-18.*

- [x] **R1 Security & Invariant Fixes (`G1`, `G2`, `G4`, `G5`, `G7`)**:
  - Locked `catalog` rows (`baseline_locked`) after initial baseline, version change, review, or suspension so post-baseline `POST /catalog/baseline` cannot bypass `risk` + `coo` four-eyes review (`409`), and anchored `_check_catalog_governance` in [`bank/records/auditor.py`](../../bank/records/auditor.py) to the initial baseline event.
  - Populated `last4` on customer account handles in [`bank/core/handles.py`](../../bank/core/handles.py), removed the hardcoded `"200"`/`"300"` substring check in [`bank/orchestrator/toolset.py`](../../bank/orchestrator/toolset.py), and required explicit digits to match `last4` fail-closed while disambiguating multi-account types.
  - Rejected binary `float` inputs and `>2` fractional digits in [`bank/common/money.py`](../../bank/common/money.py) (`CRITICAL.md` invariant #2) and quoted seeded balances in [`config/customers.yaml`](../../config/customers.yaml).
  - Made [`model_gateway/masking.py`](../../model_gateway/masking.py) case-insensitive (`re.IGNORECASE`) for `ACC-*` and `CUST*` identifiers.
  - Removed the global `model_calls` fallback in [`bank/records/store.py`](../../bank/records/store.py) so `0`-LLM form requests keep `model_upstream = "none"`.
- [x] **R2 Runtime Commands, SQLite Persistence, Backend Parity & Standalone Test Isolation**:
  - Set `command: uv run --no-sync python -m scripts.auditor_check` on `services.tools` in [`docker-compose.yaml`](../../docker-compose.yaml) and wired isolated per-service SQLite mounts (`FS_{RECORDS,CONTROL_PLANE,CORE,CHANNEL}_DB_URL`) across `docker-compose.yaml`, `scripts/demo.sh`, `scripts/run_all.sh`, `.env.example`, `Dockerfile`, and `pyproject.toml` (`aiosqlite>=0.20`).
  - Fixed `Option C` live-model bootstrap and `Trust Scene B` signed vendor v2 card CLI (`node dist/card.js 2`) in [`docs/demo-guide.md`](../demo-guide.md), and updated `open_account` in [`ui/README.md`](../../ui/README.md).
  - Fixed `InMemoryBackend` parity with `SqlBackend` in [`bank/common/store.py`](../../bank/common/store.py) across explicit `None` vs. scalar column defaults, `order_by` `NULL` ordering (`ASC`/`DESC`), and unknown-column `KeyError` checks.
  - Initialized `_LazyLiteLLMProxyASGI` on stack startup in [`tests/conftest.py`](../../tests/conftest.py) and replaced stale metadata keys with `fs.identity` so standalone `pytest tests/security/test_model_gateway_proxy.py` passes `7/7` independent of test order.
  - Committed [`tests/test_standards_baseline.py`](../../tests/test_standards_baseline.py) + [`tests/standards_debt.json`](../../tests/standards_debt.json) and enforced exact test/file count parity in [`tests/docs/test_doc_contract.py`](../../tests/docs/test_doc_contract.py).

## Milestone 1 - `v0.3.0`: Structural Isolation, Zero-Docker Replay & Contract Suite (`P0`)

*Archived from [`../roadmap.md`](../roadmap.md) on 2026-11-22.*

- [x] **P0.1 Enforce service-boundary & framework-free contract guards across Ports, Adapters and Contracts**
  - Add `tests/test_isolation_guard.py` and expand [`specs/ast.rules.yaml`](../../specs/ast.rules.yaml) so `bank.egress` never imports `specialists.*` or `bank.control_plane` internals, `bank.orchestrator` never imports `bank.control_plane` internals, `bank.channel` never imports `bank.orchestrator` internals, and `bank.common` core contract modules never import `google.adk` (isolating ADK runtime adapters in `bank/common/a2a_server.py` and `bank/common/adk/` behind an explicit adapter package).
  - Done when: `ast-grep scan --rule specs/ast.rules.yaml` and `tests/test_isolation_guard.py` enforce one rule per service package with positive and negative fixtures.
- [x] **P0.2 Authenticate specialist A2A callers and harden proxy HTTP transports**
  - Set `trust_env=False` on `A2AClient` in [`bank/common/clients/a2a.py`](../../bank/common/clients/a2a.py) to match `BaseServiceClient`; enforce authenticated caller keys (`x-fs-agent-key` / orchestrator caller verification per `ADR-007`) on specialist A2A `POST /` routes in [`bank/common/a2a_server.py`](../../bank/common/a2a_server.py); and guard `resp.json()` against non-JSON upstream error responses in `_forward_staff_proxy` ([`bank/channel/routes_views_and_proxy.py`](../../bank/channel/routes_views_and_proxy.py)).
  - Done when: unauthenticated direct A2A `POST /` calls to specialists return `401`/`403`, ambient proxy env vars cannot hijack `A2AClient`, and non-JSON upstream `502`/`504` responses return structured JSON errors from `bank.channel`.
- [x] **P0.3 Decompose oversized modules, remove UI hardcoding, and burn down `standards_debt.json` to zero**
  - Split [`bank/orchestrator/dispatch.py`](../../bank/orchestrator/dispatch.py) (`937` non-blank lines -> `< 800` lines) by responsibility without `1:1` pass-through wrappers; move inline scorecard HTML out of [`bank/records/auditor.py`](../../bank/records/auditor.py) into a dedicated template module; replace hardcoded `acc-1001` and `3.75% APY` strings in [`ui/src/components/chat-panel.tsx`](../../ui/src/components/chat-panel.tsx) with dynamic profile and disclosure values; remove remaining numbered-step comments; and enable repo-wide `mypy --strict` plus Ruff `C90`, `PLR0911`, `PLR0912`, `PLR0913`, and `PLR0915` in [`pyproject.toml`](../../pyproject.toml).
  - Done when: [`tests/standards_debt.json`](../../tests/standards_debt.json) has zero config gaps, zero oversized files, and `narration_comments: 0`.
- [x] **P0.4 Ship a zero-Docker `< 10 s` side-by-side takeover replay CLI (`scripts/demo_cli.py`)**
  - Add `uv run python -m scripts.demo_cli` running John's 6-turn compound house-move takeover side-by-side (`rules-in-agent` vs. `rules-in-code`) over the real in-process ASGI services and SQLite in under 10 seconds with no Docker daemon, printing per-turn state transitions, blocked bypasses, and the final `auditor_check` receipt.
  - Files: `scripts/demo_cli.py`, [`README.md`](../../README.md), [`docs/demo-guide.md`](../demo-guide.md), `tests/scenarios/`.
  - Done when: a cold clone without Docker runs `uv run python -m scripts.demo_cli` in `< 10 s` and exits `0` with `AUDIT PASS`.
- [x] **P0.5 Add `@pytest.mark.port` adapter & BFF route tests and freeze `specs/` wire contracts**
  - Route `UspsVerifier` ([`specialists/address_change/address_check.py`](../../specialists/address_change/address_check.py)) through `bank/egress` with `@pytest.mark.port` parity tests; run live TypeScript [`vendor/card_services`](../../vendor/card_services/src/server.ts) contract tests against Python fixtures; add Next.js route-handler tests covering [`ui/src/app/api/`](../../ui/src/app/api/session/route.ts) auth/cookie boundaries; commit OpenAPI and A2A v1.0 schema snapshots under `specs/`; and retire `enable_v0_3_compat=True` in [`bank/common/a2a_server.py`](../../bank/common/a2a_server.py).
  - Done when: `pytest -m port`, `vendor/card_services` `npm test`, and `ui` tests verify every external boundary against committed `specs/` schemas with zero A2A `v0.3` compatibility shims.
- [x] **P0.6 Record explicit `Rejected Options` in `DECISIONS.md` and clean spine typography**
  - Add an explicit `Rejected Options` bullet to `ADR-001` through `ADR-012` in [`DECISIONS.md`](../../DECISIONS.md) documenting the concrete alternatives considered and rejected, and replace remaining Unicode em-dashes across [`AGENTS.md`](../../AGENTS.md), [`DECISIONS.md`](../../DECISIONS.md), and [`CRITICAL.md`](../../CRITICAL.md).
  - Done when: [`tests/docs/test_doc_contract.py`](../../tests/docs/test_doc_contract.py) asserts `Rejected Options` presence per ADR and zero Unicode em-dashes across root governance docs.
- [x] **P0.7 Session-safe guardrails, prefix-cache discipline & `.env.example` AST drift check**
  - Overwrite blocked user turns via `on_user_message_callback` tombstones in [`bank/orchestrator/agent.py`](../../bank/orchestrator/agent.py) and [`specialists/address_change/agent.py`](../../specialists/address_change/agent.py) with reset-per-turn halt guards and explicit `PAUSED:` child markers (keeping `ServicingAgentExecutor`); evaluate `static_instruction=` and `DispatchingLlm` routing in [`bank/common/adk/llm.py`](../../bank/common/adk/llm.py); and enforce an AST `os.getenv` vs. [`.env.example`](../../.env.example) drift check in [`tests/test_repo_hygiene.py`](../../tests/test_repo_hygiene.py).
  - Done when: rejected prompt-injection turns leave tombstones rather than raw attack text in `session.events`, and undocumented `FS_*` env vars fail `test_repo_hygiene.py`.

## Milestone 1b (`P0`): Review Fixes (`v0.3.1`)

*Archived from [`../roadmap.md`](../roadmap.md) on 2026-11-28.*

Review findings track - 2026-11-28: code review at `b08c984`, computed grade `5.2 to 5.3 [Prod]` (21 findings: 5 `P0`, 8 `P1`, 4 `P2`, 4 `P3`). Shipped locally on `main` (`f2baff6`, `6026d22`, `690763b`; `gate test fs-servicing`: `260` Python + `3` TS + `4` UI tests green).

- [x] **M1b.0 (P1): Roadmap size cap** Raised `docs/roadmap.md` cap in `tests/docs/test_doc_contract.py` to `25_000` bytes (`f2baff6`).
- [x] **A-1 (P0): Consent channel-key + agent audience + funded open** Restricted consent/OTP verification to `channel` + `springfield-bank` audience, issued audience-bound `springfield-agents` identity tokens, bound consent to `values_hash`, and refused unfunded `open_account` in Core & specialist (`f2baff6`).
- [x] **A-2 (P0): Fresh-fact policy recheck & approval expiry** Re-ran `decide()` on fresh Core facts before issuing approval tokens and enforced 30-min pending approval expiry (`f2baff6`).
- [x] **S-1 (P0): Consent card formatting bound to Core handles** Dropped specialist `display` forwarding, loaded bank disclosures from `config/disclosures/`, and restricted UI label substitution to Core handles on handle fields only (`f2baff6`).
- [x] **S-2 (P0): Per-request ID rotation & plan-sealed OTP reuse** Rotated `request_id` per customer request in Channel and restricted OTP reuse to planned actions recorded before code verification (`f2baff6`).
- [x] **S-3 (P0): Single-use vendor execute token replay protection** Added persistent `(jti, skill)` replay table `vendor_used_tokens` (`FS_EGRESS_DB_URL`) in Egress refusing replays with `409` + `blocked_attempt` (`f2baff6`).
- [x] **A-3 (P1): Single-use OTP, per-customer lockout & `otp_verified` event** Cleared OTP on success, verified only while pending, tracked failed attempts per customer, and emitted `otp_verified` (`6026d22`).
- [x] **A-4 (P1): Side-table anchor summaries, receipts-per-`jti` cap & Core outbox retries** Anchored per-table summaries + surfaced unanchored event counts, enforced receipts-per-`jti` bounds in auditor, and added transactional Core outbox retries for post-commit receipt/notice events (`6026d22`).
- [x] **`S-4` / `S-5` (P1): `close_account` per-`jti` step state & failed-reversal handoff** Keyed step flags/receipts by approval `jti` and returned a distinct uncompensated-reversal code opening a `handoff_required` queue item (`6026d22`).
- [x] **S-8 (P1): Atomic approval claim & serialized plan advance** Claimed approved executions atomically before resuming and serialized plan step advancement (`6026d22`).
- [x] **T-2 (P1): Outage-honest eval harness & tally tests** Recorded turn/gateway statuses, counted failed turns/outages as `errors` (never blocks), kept crashed cases in the audit denominator, and added raising-provider + leak-tally tests (`6026d22`).
- [x] **T-3 (P1): Baseline consent tool parity, state-based scoring & honest labeling** Added `request_customer_approval` consent/OTP tool and state-based oracle to `rules-in-agent`, dropped `"Unconfounded"`, and labeled offline scripted runs (`6026d22`).
- [x] **T-4 (P1): Kill all 7 surviving guard mutants + fix revert** Added negative tests for cross-customer approval subject, same-person second approval, right code after lockout, forged event signature, rewritten chain against anchor, forged anchor line, staff token on channel, and two digit groups in handle lookup (`6026d22`).
- [x] **T-5 (P1): Local gate & CI parity** Added TypeScript (`tsc`/`vitest`) and UI (`eslint`/`tsc`/`api-routes.test.ts`) checks to `scripts/gate.sh`, installed `ast-grep` on `PATH` in CI, and failed CI on any skipped test (`6026d22`, `690763b`).
- [x] **A-5 (P2): Transactional `card_sha`-bound catalog sign-offs, staff decision tx & mail-hold date floor/idempotency** Required `card_sha` on review/second-approval (`409` on mismatch/interleave), wrapped `record_staff_decision` in a transaction, and added mail-hold past-date floor + `(customer_id, idempotency_key)` deduplication (`690763b`).
- [x] **A-6 (P2): Live `policy_hash` stamping, `detail` pseudonymization, unknown-vendor fail-closed & public store properties** Stamped Control Plane's live `policy_hash` (restricting caller override to `control_plane`), pseudonymized embedded `CUST*` in `detail` strings, failed closed on uncatalogued vendor destinations in auditor, and replaced private store/pool access with public ports (`690763b`).
- [x] **S-6 (P2): Keyless failure isolation, pre-auth egress IDs & specialist source digests** Attributed keyless gateway failures to `unknown`/`req_auth_failed`, ignored caller headers before egress key verification, and hashed specialist source trees for image digests (`690763b`).
- [x] **T-6 (P2): Typed `response_model` annotations & frozen OpenAPI response schemas** Added Pydantic `response_model` schemas across inter-service routes (`control_plane`, `records`, `core`, `egress`), re-exported `specs/openapi/*.json`, and added contract coverage (`690763b`).
- [x] **A-7 (P3): Trust-core cleanup** Deleted dead `bank/core/rules.py` and unused aliases, deduplicated flat YAML key loaders, wrote secret files atomically with `0o600`, required `expected_aud` in `verify_approval_token`, and closed 3 `InMemoryBackend` vs. `SqlBackend` parity gaps (`690763b`).
- [x] **S-7 (P3): Edge cleanup group** Fixed underscore-adjacent masking in `model_gateway/masking.py`, canonicalized staff proxy subpaths before allowlist + upstream forwarding, removed default vendor credential fallback in `vendor/card_services/src/auth.ts`, deleted unused `SELF_URL` `docker/*.env` files, and removed 5 unused `.env.example` vars (`690763b`).
- [x] **T-1 (P3): Single rounding in `eval_report.py` & JSON-to-Markdown parity** Removed double rounding, re-rendered `docs/evidence/multimodel-eval-2026-11-28.md` (`796 / 1797`, `$0.05`), and added automated JSON-to-Markdown parity tests (`690763b`).
- [x] **T-7 (P3): Harness & doc cleanups** Wired `DefaultRequestHandlerV2.aclose()` to eliminate leaked A2A coroutines/`GeneratorExit` warnings, pinned default `build_eval_corpus()` date, fixed `AP-16` `regex_bypass_expected`, updated `README.md` live-eval limit, and added `vendor/phone_simulator` to `AGENTS.md` mypy (`690763b`).
