# Governed Banking Agents - Roadmap

The ordered list of upcoming work. There is no `TODO.md`. Hard invariants live in [`CRITICAL.md`](../CRITICAL.md), architectural decisions in [`DECISIONS.md`](../DECISIONS.md), visual rules in [`.stitch/DESIGN.md`](../.stitch/DESIGN.md), and implemented pass history in [`archive/roadmap-history.md`](archive/roadmap-history.md) (archive completed milestones or `- [x]` items with `proj-test roadmap-archive fs-servicing --done`).

## Where we are

Passes A through F, Wave 2 `R1`/`R2`, and `Milestone 1` (`v0.3.0`, `R3`, `P0.1`-`P0.7`) are shipped on `main` (`225` Python tests across `29` files, `2` TypeScript vendor tests, `3` Next.js BFF route tests, zero `standards_debt.json` gaps, `< 10 s` zero-Docker `scripts/demo_cli.py`, and frozen `specs/` snapshots). `L1` and `L2` remain locked while `L3` stays unlocked (2026-11-28 post-`P-L3(a)` `/showcase-panel` on `8c23cb6` / `720w` `README.md`: `R1-L3 7.2/10`, `I-Score 62/100 B`, `3/6` `Stop & Read`, `0/4` `1:1 Proof`, `0` Scope Warnings with `6/6` `general-portable`, Wave 1B `6/6` `YES Q1` projecting `64 B` with `0/3` prose-only flips and `72 A` with Milestone 2 receipts) before re-running Wave 2 (`L4`) and flipping repository visibility to Public.

## Milestones at a glance

| # | Milestone | Priority | Done when |
| :--- | :--- | :---: | :--- |
| **M2** | **`Class 3` Multi-Model Live Eval & Boundary Receipts** | `P1` | `N >= 100` multi-model `rules-in-agent` vs. `rules-in-code` receipts published in `docs/evidence/`, deepened `G1`/`G4`/A2A negative tests, legacy-core write-adapter receipt, and per-agent asymmetric caller identity green, and `/showcase-panel` clears `>= 4/6` `Stop & Read` + Wave 2 (`L4`). |

## Milestone 2 (`P1`): `Class 3` Multi-Model Live Eval & Boundary Receipts

- [ ] **M2.1 (`Class 3` `N >= 100` multi-model live evaluation benchmark):** *(Implemented locally with `0` errors across `N = 360` paired runs on 3 model families in `docs/evidence/multimodel-eval-2026-11-28.{md,json}` — pending commit & `v0.4.0` release)* Build and run `scripts/eval_multimodel.py` (with offline unit tests under `tests/`) executing `>= 100` adversarial multi-turn takeover, prompt-injection, and benign servicing conversations across `>= 2` model families via `model-gateway` / LiteLLM (`gemini-3.8-flash` plus at least one non-Google or open-weight provider), comparing `rules-in-agent` vs. `rules-in-code` on unauthorized core-write rate, benign false-hold/completion rate, 95% Wilson confidence intervals, latency percentiles (`p50`/`p95`), and token cost, and publish the reproducible report + raw summary JSON in `docs/evidence/`.
- [ ] **M2.2 (Deepen `G1`, `G4` & 4-stack `A2A v1.0` negative receipts):** Expand `G1` (`2/2` in `tests/scenarios/test_scene_a_attack.py`) and `G4` (`2/2` in `tests/scenarios/test_scene_b_vendor_v2.py`) beyond 2-case smoke checks (cross-customer prompt injection variants, value-tampered/stale approval tokens, mid-session vendor revocation) and verify 4-stack (`ADK`, `LangGraph`, Python, TypeScript) `A2A v1.0` fail-closed boundary receipts (`tests/contracts/test_port_contracts.py`, `tests/contracts/test_card_vendor_contract.py`) linked from `README.md`.
- [ ] **M2.3 (Non-bypassable legacy-core write-adapter receipt):** Build and test a runnable write-adapter facade fronting a token-unaware legacy-core stub (`bank/core/write_adapter.py` + `tests/contracts/test_legacy_write_adapter.py`), proving direct writes fail closed without a verified `x-fs-approval` JWS bound to canonical `values_hash` and `(jti, step)` idempotency, retiring the brownfield `"Greenfield core"` adoption blocker.
- [ ] **M2.4 (Per-agent asymmetric caller identity replacing shared caller secrets):** Replace static pre-shared `x-fs-agent-key` / `x-fs-service-key` / `x-fs-egress-key` caller secrets (`bank/common/keys.py`, `bank/common/http_auth.py`, `bank/common/clients/`, `bank/core/auth.py`, `bank/egress/vendor_auth.py`, `bank/common/a2a_server.py`, `vendor/card_services/`) with per-agent Ed25519-signed caller assertions (or mTLS-compatible asymmetric tokens) so internal vs. vendor attribution in the Ed25519 audit chain is non-repudiable and revocation remains fail-closed.
- [ ] **M2.5 (Post-receipt README update, `/showcase-panel` & Public-flip gate):** Fold `M2.1`-`M2.4` receipts and word-neutral `L3` micro-cuts (`225+` pass/total denominators, plain `G4` wording, `no Docker` CLI scope, `G4` silent vendor-drift and call-back candor, verified banking-incumbent check) into `README.md`, re-run `/showcase-panel fs-servicing` (Wave 1 `L3` + Wave 2 `L4` deep audit), decide whether to unlock `L2` `architecture_card.svg` to cut `44w -> <= 35w` and branch `Outbound data` away from `Core banking`, review locking `L3`, and flip GitHub visibility to Public.

## Unscheduled backlog

Items below have no target release and use plain bullets rather than `- [ ]` checkboxes so `work_sync.py` counts only scheduled milestone checkboxes above. Promote an item into a milestone (`- [ ]`) when scheduling it.

- **Detached Ed25519-signed JSON audit bundle (`scripts/auditor_check.py --bundle-out`):** Emit a machine-verifiable signed JSON compliance bundle alongside `--json` and `--html` scorecards for external archival.

## Shipped

- **Passes A-F (Governed Servicing Rebuild):** 15-container A2A v1.0 servicing platform across ADK, LangGraph, Python, and TypeScript with Ed25519 JWS approvals, two outbound doors (`model-gateway` + `egress`), hash-chained `records` + isolated `anchor-writer`, Next.js 16 customer/staff UI, and `auditor_check` - [archive](archive/roadmap-history.md#passes-a-f-governed-servicing-rebuild)
- **Wave 2 R1 and R2 Remediation:** Post-baseline four-eyes lock, fail-closed `last4` handle lookup, float/sub-cent `Decimal` guard, case-insensitive gateway masking, zero-LLM `model_upstream` isolation, isolated SQLite persistence (`FS_*_DB_URL`), `InMemoryBackend` SQLite parity, standalone `test_model_gateway_proxy.py` isolation, and enforced README test/file count parity - [archive](archive/roadmap-history.md#wave-2-r1-and-r2-remediation)
- **Milestone 1 - `v0.3.0`: Structural Isolation, Zero-Docker Replay & Contract Suite (`P0`):** Service-boundary & ADK isolation guards, authenticated specialist A2A callers + `trust_env=False`, zero-debt `standards_debt.json` (`mypy --strict` + decomposed `dispatch.py`), zero-Docker `< 10 s` `scripts/demo_cli.py`, `@pytest.mark.port` suite + frozen `specs/` + Next.js BFF tests (A2A `v0.3` retired), ADR `Rejected Options` + em-dash cleanup, and `PromptInjectionGuardPlugin` tombstones + `.env.example` AST drift check - [archive](archive/roadmap-history.md#milestone-1---v030-structural-isolation-zero-docker-replay-contract-suite-p0)

