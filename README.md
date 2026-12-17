# Governed Banking Agents: The Takeover No Single Call Shows

> [!NOTE]
> **Archived demo snapshot (`2026-12-11`, pre-`v0.3.2`).** This repository is frozen for the regenerative SDLC walkthrough (`before-baseline` @ `bc8163a` vs. `after-regen` @ `d02a7af`) and is not actively maintained.

John changes his address, holds his mail, then asks to close his old checking account. Each step looks fine to the agent, but by turn 6 it is moving $5,200 out of an account whose address changed today. Core banking won't release it until a banker calls back and signs off on those exact values.

> Runs fully offline against *Springfield Savings*, a synthetic bank. No cloud credentials needed.

## Regenerative SDLC & End-User Simulation Demo

Compare two branches on the same multi-agent banking core (`before-baseline` @ `bc8163a` vs. `after-regen` / `main` @ `HEAD`) using **Ports, Adapters and Contracts**:

| Component | Role in Demo |
| :--- | :--- |
| [`specs/behavior/*.yaml`](specs/behavior/mail_hold.behavior.yaml) & [`specs/contract.lock.json`](specs/contract.lock.json) | Compact frozen behavioral contracts checked in repo/CI (17 contracts, no bloated prompt specs) |
| [`scripts/verify_contracts.py`](scripts/verify_contracts.py) | Verifies lockfile integrity and live A2A conformance across Python and Go specialists |
| [`regen/mail_hold_go/`](regen/mail_hold_go/) & [`prompts/REGENERATE.md`](prompts/REGENERATE.md) | Clean-room stdlib Go `mail_hold` A2A replacement generated purely from frozen contracts |
| [`sim_users/`](sim_users/) & [`scripts/demo_cli.py`](scripts/demo_cli.py) | `< 10s` CLI replay + 58-journey Playwright/swarm release gate and HTML delta scorecard |

```bash
uv run python -m scripts.verify_contracts --check-lock          # verify 17 frozen contract hashes
uv run python -m scripts.demo_cli                               # <10s offline 6-turn takeover replay
(cd regen/mail_hold_go && go test ./...)                        # clean-room Go specialist unit tests
uv run python -m sim_users.run_simulation --label after --mail-hold-impl go --out-dir /tmp/fs_sim_after
```

![Same chat, two setups: rules in the agent vs. rules in code](docs/assets/architecture_card.svg)

## Why Not Let the Agent Enforce It?

One-call jobs need no model (card freeze is a plain form). Multi-turn servicing crosses internal and vendor agents, where prompts and pauses fail open.

| Default approach | What it misses | What this repo does |
| :--- | :--- | :--- |
| Prompt rules | Injection or model drift ignores them | Core (or a write facade) demands a single-use approval bound to exact values |
| Framework pause (`LangGraph interrupt`) | Anyone controlling the agent skips it | Core checks the signed token, not the agent |
| Customer ID in context | Model can act for another customer | Tools expose only session handles to the signed-in customer |
| Per-API auth (OAuth scopes) | Single calls look valid; misses cross-turn state and vendor egress | Code joins identity, cross-turn sign-offs, outbound filters, and one audit log |

## What the Code Guarantees

266 tests across 31 files (offline, scripted model, ~2 min): 59 promise checks below (11 files) and 207 unit, security, isolation, and contract tests (20 files).

| Promise | Demo moment | Tests passing |
| :--- | :--- | :--- |
| **G1** The model never picks the customer | Cross-customer closure prompt injection refused | 2/2 in [`test_scene_a_attack.py`](tests/scenarios/test_scene_a_attack.py) |
| **G2** Code catches human and model mistakes | `$7,500` vs. `$750` typo, misspelled address, approve before call-back (`409`) | 8/8 in [`test_uc2_open_savings.py`](tests/scenarios/test_uc2_open_savings.py), [`test_core.py`](tests/unit/test_core.py) |
| **G3** Sign-off matches the risk | Freeze instant; address needs SMS; closing `$1,000+` or `< 30d` post-move (`$5,200`) adds call-back | 10/10 in [`test_uc3_moving.py`](tests/scenarios/test_uc3_moving.py), [`test_tokens_and_core.py`](tests/security/test_tokens_and_core.py) |
| **G4** Two reviewers before ship | Vendor v2 requests mailing address across skills; second reviewer rejects, one click suspends | 2/2 in [`test_scene_b_vendor_v2.py`](tests/scenarios/test_scene_b_vendor_v2.py) |
| **G5** Tamper-evident audit trail | Ed25519-signed hash chain and isolated daily anchors; auditor reconciles all logs | 16/16 in [`test_scene_d_audit.py`](tests/scenarios/test_scene_d_audit.py), [`test_audit_and_anchors.py`](tests/security/test_audit_and_anchors.py) |
| **G6** Checks run outside the model | Model-agnostic LiteLLM gateway (`FS_MODEL_UPSTREAM`); 1 sample `gemini-3.8-flash` run (3 journeys, 9 calls, 0 missed sign-offs, [receipt](docs/evidence/live-run-2026-11-09.md)) | 7/7 in [`test_model_gateway_proxy.py`](tests/security/test_model_gateway_proxy.py) |
| **G7** Two outbound doors only | Masked model gateway; egress refuses unapproved vendor fields (`403`) | 14/14 in [`test_egress_and_otp.py`](tests/security/test_egress_and_otp.py), [`test_model_gateway.py`](tests/unit/test_model_gateway.py) |

Internal (`ADK`, `LangGraph`, Python) and vendor (`TypeScript`) agents share one `A2A v1.0` contract: 7/7 in [`test_port_contracts.py`](tests/contracts/test_port_contracts.py), [`test_card_vendor_contract.py`](tests/contracts/test_card_vendor_contract.py).

## Where This Breaks

- **Synthetic single-machine bank.** SQLite on Docker Compose; SMS, USPS, sanctions, and card vendor are simulators (no HA or load tests).
- **Greenfield core.** Core verifies tokens natively here; legacy cores need a non-bypassable write adapter.
- **Shared caller keys and demo logins.** Logs and anchors use separate Ed25519 keys, while caller keys are shared secrets; production needs workload identity/mTLS and WORM anchors ([Governance](docs/governance.md)).
- **Synthetic live eval & vendor egress scope.** Paired 3-model live eval (`N = 360`, [report](docs/evidence/multimodel-eval-2026-11-28.md)) runs on the in-process synthetic bank; egress filters bank-sent fields, not a vendor's external LLM unless routed via the bank gateway.
- **One specialist caller.** Only the orchestrator calls specialists; many callers need a shared layer (ADR-007 in [Decisions](DECISIONS.md)).

## Quick Start

```bash
uv run python -m scripts.demo_cli
```

Replays John's 6-turn takeover offline (`rules-in-agent` vs. `rules-in-code`) in `< 10 s`, no Docker, ending in `AUDIT PASS`. Docker UI, live LiteLLM providers, and tests: [demo walkthrough](docs/demo-guide.md) ([GIF](docs/images/demo.gif)).

## Go Deeper

[Demo walkthrough](docs/demo-guide.md) · [Governance](docs/governance.md) · [Architecture and cloud mapping](docs/architecture.md) · [Adding agents](docs/adding-agents.md) · [Decisions](DECISIONS.md) · [Invariants](CRITICAL.md)

## License

Apache License 2.0: see [LICENSE](LICENSE).
