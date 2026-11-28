# Governed Banking Agents - Roadmap

The ordered list of upcoming work. There is no `TODO.md`. Hard invariants live in [`CRITICAL.md`](../CRITICAL.md), architectural decisions in [`DECISIONS.md`](../DECISIONS.md), visual rules in [`.stitch/DESIGN.md`](../.stitch/DESIGN.md), and implemented pass history in [`archive/roadmap-history.md`](archive/roadmap-history.md) (archive completed milestones or `- [x]` items with `proj-test roadmap-archive fs-servicing --done`).

## Where we are

Passes A through F, Wave 2 `R1`/`R2`, and `Milestone 1` (`v0.3.0`, `R3`, `P0.1`–`P0.7`) are shipped on `main` (`225` Python tests across `29` files, `2` TypeScript vendor tests, `3` Next.js BFF route tests, zero `standards_debt.json` gaps, `< 10 s` zero-Docker `scripts/demo_cli.py`, and frozen `specs/` snapshots). `L1` and `L2` remain locked while `L3` stays unlocked (2026-11-28 `/showcase-panel` on `730w` `README.md`: `R1-L3 6.5/10`, `I-Score 62/100 B`, `3/6` `Stop & Read`, `0/4` `1:1 Proof`, Wave 1B `6/6` `YES Q1` projecting `65 B` after `P-L3(a)` prose fixes and `71 A` with `Milestone 2` empirical receipts) before re-running Wave 2 (`L4`) and flipping repository visibility to Public.

## Milestones at a glance

| # | Milestone | Priority | Done when |
| :--- | :--- | :---: | :--- |
| **M2** | **`Class 3` Multi-Model Live Eval & Boundary Receipts** | `P1` | `N >= 100` multi-model `rules-in-agent` vs. `rules-in-code` receipts published in `docs/evidence/`, deepened `G1`/`G4`/A2A negative tests green, and `/showcase-panel` clears `>= 4/6` `Stop & Read` + Wave 2 (`L4`). |

## Milestone 2 (`P1`): `Class 3` Multi-Model Live Eval & Boundary Receipts

- [ ] **M2.1 (`Class 3` `N >= 100` multi-model live evaluation benchmark):** Build and run an evaluation harness executing `>= 100` adversarial multi-turn takeover and benign servicing conversations across `>= 2` model families via `model-gateway` / LiteLLM (`gemini-3.8-flash` plus at least one non-Google or open-weight provider), comparing `rules-in-agent` vs. `rules-in-code` on unauthorized core-write rate, benign false-hold/completion rate, 95% confidence intervals, latency percentiles, and token cost in `docs/evidence/`.
- [ ] **M2.2 (Deepen `G1`, `G4` & 4-stack `A2A v1.0` negative receipts):** Expand `G1` (`2/2`) and `G4` (`2/2`) beyond 2-case smoke checks (cross-customer prompt injection variants, value-tampered/stale approval tokens, mid-session vendor revocation) and verify 4-stack (`ADK`, `LangGraph`, Python, TypeScript) A2A fail-closed boundary receipts linked from `README.md`.
- [ ] **M2.3 (Post-receipt `/showcase-panel` & Public-flip gate):** Re-run `/showcase-panel fs-servicing` (Wave 1 `L3` + Wave 2 `L4` deep audit) against `M2.1`/`M2.2` receipts (and decide whether to unlock `L2` `architecture_card.svg` to cut `44w -> <= 35w` and separate `Outbound data` from the `Core banking` arrow), review locking `L3` in `REPOSITORIES.md`, and flip GitHub visibility to Public.

## Unscheduled backlog

Items below have no target release and use plain bullets rather than `- [ ]` checkboxes so `work_sync.py` counts only scheduled milestone checkboxes above. Promote an item into a milestone (`- [ ]`) when scheduling it.

- **Detached Ed25519-signed JSON audit bundle (`scripts/auditor_check.py --bundle-out`):** Emit a machine-verifiable signed JSON compliance bundle alongside `--json` and `--html` scorecards for external archival.

## Shipped

- **Passes A-F (Governed Servicing Rebuild):** 15-container A2A v1.0 servicing platform across ADK, LangGraph, Python, and TypeScript with Ed25519 JWS approvals, two outbound doors (`model-gateway` + `egress`), hash-chained `records` + isolated `anchor-writer`, Next.js 16 customer/staff UI, and `auditor_check` - [archive](archive/roadmap-history.md#passes-a-f-governed-servicing-rebuild)
- **Wave 2 R1 and R2 Remediation:** Post-baseline four-eyes lock, fail-closed `last4` handle lookup, float/sub-cent `Decimal` guard, case-insensitive gateway masking, zero-LLM `model_upstream` isolation, isolated SQLite persistence (`FS_*_DB_URL`), `InMemoryBackend` SQLite parity, standalone `test_model_gateway_proxy.py` isolation, and enforced README test/file count parity - [archive](archive/roadmap-history.md#wave-2-r1-and-r2-remediation)
- **Milestone 1 - `v0.3.0`: Structural Isolation, Zero-Docker Replay & Contract Suite (`P0`):** Service-boundary & ADK isolation guards, authenticated specialist A2A callers + `trust_env=False`, zero-debt `standards_debt.json` (`mypy --strict` + decomposed `dispatch.py`), zero-Docker `< 10 s` `scripts/demo_cli.py`, `@pytest.mark.port` suite + frozen `specs/` + Next.js BFF tests (A2A `v0.3` retired), ADR `Rejected Options` + em-dash cleanup, and `PromptInjectionGuardPlugin` tombstones + `.env.example` AST drift check - [archive](archive/roadmap-history.md#milestone-1---v030-structural-isolation-zero-docker-replay-contract-suite-p0)

