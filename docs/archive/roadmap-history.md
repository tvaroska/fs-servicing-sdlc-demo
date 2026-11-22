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
