# Governed Banking Agents: The Takeover No Single Call Shows

John changes his address, holds his mail, then asks to close his old checking account. Each step looks fine to the agent, but by turn 6 it is moving $5,200 out of an account whose address changed today. Core banking won't release it until a banker calls back and signs off on those exact values.

> Runs fully offline against *Springfield Savings*, a synthetic bank. No cloud credentials needed.

![Same chat, two setups: rules in the agent vs. rules in code](docs/assets/architecture_card.svg)

## Why Not Let the Agent Enforce It?

An agent sees the whole conversation, but it can be talked out of a rule or skip its own pause. Where one call is the whole job, keep it simple: a card freeze here is a plain web form with no model.

| Default approach | What it misses | What this repo does instead |
| :--- | :--- | :--- |
| Rules in the agent's instructions | A prompt injection or a confident model ignores them | Core banking refuses account and money changes without a single-use signed approval bound to the exact values |
| Approval pause inside the agent framework (a LangGraph interrupt) | Whoever controls the agent can skip the pause, so it fails open | Core banking checks the token, not the agent |
| Customer ID in the agent's context | The model can act for someone else | Tools only get handles to the signed-in customer's own accounts |

## What the Code Guarantees

224 tests across 29 files, all passing offline on the scripted model in about 2 minutes, with no credentials.

| Promise | Demo moment | Tests passing |
| :--- | :--- | :--- |
| **G1** The model never picks the customer | Prompt injection to close another customer's account is refused | 2/2 in [`test_scene_a_attack.py`](tests/scenarios/test_scene_a_attack.py) |
| **G2** Code catches human and model mistakes | `$7,500` vs. `$750` typo, misspelled address, banker approving before the call-back (`409`) | 6/6 in [`test_uc2_open_savings.py`](tests/scenarios/test_uc2_open_savings.py), [`test_core.py`](tests/unit/test_core.py) |
| **G3** Sign-off matches the risk | Card freeze is instant; address change needs an SMS code; closing `$1,000+` or `< 30` days after an address change (`$5,200` today) adds a call-back | 7/7 in [`test_uc3_moving.py`](tests/scenarios/test_uc3_moving.py), [`test_tokens_and_core.py`](tests/security/test_tokens_and_core.py) |
| **G4** No agent ships without two reviewers | Vendor v2 gets mailing address on every skill by mistake; a second reviewer rejects it, and one click suspends the agent | 2/2 in [`test_scene_b_vendor_v2.py`](tests/scenarios/test_scene_b_vendor_v2.py) |
| **G5** Every action is tamper-evident | Signed, hash-chained records and daily anchors; the auditor reconciles agent, model, and vendor call logs | 12/12 in [`test_scene_d_audit.py`](tests/scenarios/test_scene_d_audit.py), [`test_audit_and_anchors.py`](tests/security/test_audit_and_anchors.py) |
| **G6** Safety does not depend on the model | Checks run in code; one live `gemini-3.8-flash` run (3 journeys, 9 model calls) passed the auditor check with 0 missing approvals ([live run](docs/evidence/live-run-2026-11-09.md)) | 7/7 in [`test_model_gateway_proxy.py`](tests/security/test_model_gateway_proxy.py) |
| **G7** Data leaves through two doors only | Masked model gateway; vendor egress guard refuses unapproved fields (`403`) | 9/9 in [`test_egress_and_otp.py`](tests/security/test_egress_and_otp.py), [`test_model_gateway.py`](tests/unit/test_model_gateway.py) |

Four agent frameworks talk only over A2A v1.0, and only a signed token moves core banking.

## Where This Breaks

- **Synthetic world.** One fictional bank on SQLite; SMS, USPS, sanctions, and the card vendor are simulators.
- **Shared-secret service keys and demo passwords.** Production needs workload identity or mTLS ([Governance](docs/governance.md)).
- **Thin live-model evidence.** One live run: 3 journeys, 9 model calls. Tests use a scripted model. Not a benchmark.
- **One caller of specialists.** Only the orchestrator calls specialists; with many callers, move these checks into a shared layer (ADR-007 in [Decisions](DECISIONS.md)).
- **One machine.** Docker Compose, no high availability or load testing.

## Quick Start

**Instant replay (no Docker, `< 10 s`):**

```bash
uv run python -m scripts.demo_cli
```

Replays John's 6-turn compound house-move takeover side-by-side (`rules-in-agent` vs. `rules-in-code`) over the real in-process ASGI services and SQLite with ephemeral Ed25519 keys, printing per-turn transitions, blocked bypasses, and `AUDIT PASS`.

**Full 15-container UI stack (Docker):**

```bash
bash scripts/demo.sh
```

Needs Docker. Starts 15 containers offline with fresh keys at http://127.0.0.1:3000. Logins, the phone simulator, a [walkthrough GIF](docs/images/demo.gif), and the auditor check (`docker compose --profile tools run --rm tools`) live in [demo walkthrough](docs/demo-guide.md). For a live model, run `gcloud auth application-default login` and follow [Option C](docs/demo-guide.md#option-c-live-model-on-the-gemini-platform).

**Tests:** `uv sync --extra dev --extra gateway && uv run pytest`

## Go Deeper

[Demo walkthrough](docs/demo-guide.md) · [Governance](docs/governance.md) · [Architecture and Google Cloud mapping](docs/architecture.md) · [Adding agents](docs/adding-agents.md) · [Decisions](DECISIONS.md) · [Invariants](CRITICAL.md)

## License

Apache License 2.0: see [LICENSE](LICENSE).
