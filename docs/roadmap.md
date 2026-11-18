# Governed Banking Agents - Roadmap

The ordered list of upcoming work. There is no `TODO.md`. Hard invariants live in [`CRITICAL.md`](../CRITICAL.md), architectural decisions in [`DECISIONS.md`](../DECISIONS.md), visual rules in [`.stitch/DESIGN.md`](../.stitch/DESIGN.md), and implemented pass history in [`archive/roadmap-history.md`](archive/roadmap-history.md) (archive completed milestones or `- [x]` items with `proj-test roadmap-archive fs-servicing --done`).

## Where we are

Passes A through F plus the Wave 2 `R1` and `R2` security, SQLite runtime, CLI, and standalone test-isolation fixes are shipped on `main` (`178` Python tests across `25` files + `2` TypeScript vendor tests). `L1` and `L2` are locked (`I-Score 62 B`, `4/6` `Stop & Read`), and row `G3` in [`README.md`](../README.md) now names both call-back triggers (`$1,000+` balance or address change within 30 days) while `L3` stays unlocked pending `Milestone 1` (`P0`).

`Milestone 1` (`P0`) below tracks every remaining `R3` architectural hardening, zero-Docker cold-start, contract-test, and standards-ratchet item before flipping repository visibility to Public.

## Milestones at a glance

| # | Milestone | Priority | Done when |
| :--- | :--- | :--- | :--- |
| 1 | `v0.3.0` - Structural Isolation, Zero-Docker Replay & Contract Suite (`R3`) | `P0` | Service-boundary import guards, caller auth, `< 800` LOC module caps, zero-debt strict lint/typing, `< 10 s` CLI replay, and port contract snapshots are green |

## Milestone 1 - `v0.3.0`: Structural Isolation, Zero-Docker Replay & Contract Suite (`P0`)

- [ ] **P0.1 Enforce service-boundary & framework-free contract guards across Ports, Adapters and Contracts**
  - Add `tests/test_isolation_guard.py` and expand [`specs/ast.rules.yaml`](../specs/ast.rules.yaml) so `bank.egress` never imports `specialists.*` or `bank.control_plane` internals, `bank.orchestrator` never imports `bank.control_plane` internals, `bank.channel` never imports `bank.orchestrator` internals, and `bank.common` core contract modules never import `google.adk` (isolating ADK runtime adapters in `bank/common/a2a_server.py` and `bank/common/llm.py` behind an explicit adapter package).
  - Done when: `ast-grep scan --rule specs/ast.rules.yaml` and `tests/test_isolation_guard.py` enforce one rule per service package with positive and negative fixtures.
- [ ] **P0.2 Authenticate specialist A2A callers and harden proxy HTTP transports**
  - Set `trust_env=False` on `A2AClient` in [`bank/common/clients/a2a.py`](../bank/common/clients/a2a.py) to match `BaseServiceClient`; enforce authenticated caller keys (`x-fs-agent-key` / orchestrator caller verification per `ADR-007`) on specialist A2A `POST /` routes in [`bank/common/a2a_server.py`](../bank/common/a2a_server.py); and guard `resp.json()` against non-JSON upstream error responses in `_forward_staff_proxy` ([`bank/channel/routes_views_and_proxy.py`](../bank/channel/routes_views_and_proxy.py)).
  - Done when: unauthenticated direct A2A `POST /` calls to specialists return `401`/`403`, ambient proxy env vars cannot hijack `A2AClient`, and non-JSON upstream `502`/`504` responses return structured JSON errors from `bank.channel`.
- [ ] **P0.3 Decompose oversized modules, remove UI hardcoding, and burn down `standards_debt.json` to zero**
  - Split [`bank/orchestrator/dispatch.py`](../bank/orchestrator/dispatch.py) (`937` non-blank lines -> `< 800` lines) by responsibility without `1:1` pass-through wrappers; move inline scorecard HTML out of [`bank/records/auditor.py`](../bank/records/auditor.py) into a dedicated template module; replace hardcoded `acc-1001` and `3.75% APY` strings in [`ui/src/components/chat-panel.tsx`](../ui/src/components/chat-panel.tsx) with dynamic profile and disclosure values; remove remaining numbered-step comments; and enable repo-wide `mypy --strict` plus Ruff `C90`, `PLR0911`, `PLR0912`, `PLR0913`, and `PLR0915` in [`pyproject.toml`](../pyproject.toml).
  - Done when: [`tests/standards_debt.json`](../tests/standards_debt.json) has zero config gaps, zero oversized files, and `narration_comments: 0`.
- [ ] **P0.4 Ship a zero-Docker `< 10 s` side-by-side takeover replay CLI (`scripts/demo_cli.py`)**
  - Add `uv run python -m scripts.demo_cli` running John's 6-turn compound house-move takeover side-by-side (`rules-in-agent` vs. `rules-in-code`) over the real in-process ASGI services and SQLite in under 10 seconds with no Docker daemon, printing per-turn state transitions, blocked bypasses, and the final `auditor_check` receipt.
  - Files: `scripts/demo_cli.py`, [`README.md`](../README.md), [`docs/demo-guide.md`](demo-guide.md), `tests/scenarios/`.
  - Done when: a cold clone without Docker runs `uv run python -m scripts.demo_cli` in `< 10 s` and exits `0` with `AUDIT PASS`.
- [ ] **P0.5 Add `@pytest.mark.port` adapter & BFF route tests and freeze `specs/` wire contracts**
  - Route `UspsVerifier` ([`specialists/address_change/address_check.py`](../specialists/address_change/address_check.py)) through `bank/egress` with `@pytest.mark.port` parity tests; run live TypeScript [`vendor/card_services`](../vendor/card_services/src/server.ts) contract tests against Python fixtures; add Next.js route-handler tests covering [`ui/src/app/api/`](../ui/src/app/api/session/route.ts) auth/cookie boundaries; commit OpenAPI and A2A v1.0 schema snapshots under `specs/`; and retire `enable_v0_3_compat=True` in [`bank/common/a2a_server.py`](../bank/common/a2a_server.py).
  - Done when: `pytest -m port`, `vendor/card_services` `npm test`, and `ui` tests verify every external boundary against committed `specs/` schemas with zero A2A `v0.3` compatibility shims.
- [ ] **P0.6 Record explicit `Rejected Options` in `DECISIONS.md` and clean spine typography**
  - Add an explicit `Rejected Options` bullet to `ADR-001` through `ADR-012` in [`DECISIONS.md`](../DECISIONS.md) documenting the concrete alternatives considered and rejected, and replace remaining Unicode em-dashes across [`AGENTS.md`](../AGENTS.md), [`DECISIONS.md`](../DECISIONS.md), and [`CRITICAL.md`](../CRITICAL.md).
  - Done when: [`tests/docs/test_doc_contract.py`](../tests/docs/test_doc_contract.py) asserts `Rejected Options` presence per ADR and zero Unicode em-dashes across root governance docs.
- [ ] **P0.7 Session-safe guardrails, prefix-cache discipline & `.env.example` AST drift check**
  - Overwrite blocked user turns via `on_user_message_callback` tombstones in [`bank/orchestrator/agent.py`](../bank/orchestrator/agent.py) and [`specialists/address_change/agent.py`](../specialists/address_change/agent.py) with reset-per-turn halt guards and explicit `PAUSED:` child markers (keeping `ServicingAgentExecutor`); evaluate `static_instruction=` and `DispatchingLlm` routing in [`bank/common/llm.py`](../bank/common/llm.py); and enforce an AST `os.getenv` vs. [`.env.example`](../.env.example) drift check in [`tests/test_repo_hygiene.py`](../tests/test_repo_hygiene.py).
  - Done when: rejected prompt-injection turns leave tombstones rather than raw attack text in `session.events`, and undocumented `FS_*` env vars fail `test_repo_hygiene.py`.

## Unscheduled backlog

Items below have no target release and use plain bullets rather than `- [ ]` checkboxes so `work_sync.py` counts only the 7 scheduled `P0` tasks above. Promote an item into a milestone (`- [ ]`) when scheduling it.

- **`Class 3` (`A`-tier) multi-turn live evaluation benchmark (`N >= 100`):** Run `>= 100` adversarial multi-turn takeover and benign servicing conversations against live Gemini models alongside a deterministic `rules-in-agent` vs. `rules-in-code` replay baseline, reporting blocked-takeover rate, benign false-hold rate, latency percentiles, and token cost in `docs/evidence/`.
- **Detached Ed25519-signed JSON audit bundle (`scripts/auditor_check.py --bundle-out`):** Emit a machine-verifiable signed JSON compliance bundle alongside `--json` and `--html` scorecards for external archival.

## Shipped

- **Passes A-F (Governed Servicing Rebuild):** 15-container A2A v1.0 servicing platform across ADK, LangGraph, Python, and TypeScript with Ed25519 JWS approvals, two outbound doors (`model-gateway` + `egress`), hash-chained `records` + isolated `anchor-writer`, Next.js 16 customer/staff UI, and `auditor_check` - [archive](archive/roadmap-history.md#passes-a-f-governed-servicing-rebuild)
- **Wave 2 R1 and R2 Remediation:** Post-baseline four-eyes lock, fail-closed `last4` handle lookup, float/sub-cent `Decimal` guard, case-insensitive gateway masking, zero-LLM `model_upstream` isolation, isolated SQLite persistence (`FS_*_DB_URL`), `InMemoryBackend` SQLite parity, standalone `test_model_gateway_proxy.py` isolation, and enforced README test/file count parity - [archive](archive/roadmap-history.md#wave-2-r1-and-r2-remediation)
