# Governed Banking Agents: The Takeover No Single Call Shows

John changes his address, holds his mail, then asks to close his old checking account. A gateway sees each call as valid, but by turn 6 the agent is moving $5,200 out of an account whose address changed today. Core banking won't release it until a banker calls back and signs off on those exact values.

> Runs fully offline against *Springfield Savings*, a synthetic bank. No cloud credentials needed.

![Same chat, two setups: gateway only vs. code checks in front of core banking](docs/assets/architecture_card.svg)

## Why Not Just an API Gateway?

A gateway checks one call at a time, and in a chat the risk builds across calls. Where one call is the whole job, keep it simple: a card freeze here is a plain web form with no model.

| Default approach | What it misses | What this repo does instead |
| :--- | :--- | :--- |
| API gateway on agent traffic | The conversation and the customer's risk state | Single-use signed approval bound to the exact values; core banking refuses account and money changes without it |
| Approval pause inside the agent framework | Whoever controls the agent can skip the pause, so it fails open | Core banking checks the token, not the agent |
| Customer ID in the prompt | One prompt injection and the model acts for someone else | Tools only get handles to the signed-in customer's own accounts |

## What the Code Guarantees

| Promise | Demo moment | Tests |
| :--- | :--- | :--- |
| **G1** The model never picks the customer | Prompt injection to close another customer's account is refused | [`test_scene_a_attack.py`](tests/scenarios/test_scene_a_attack.py) |
| **G2** Code catches human and model mistakes | `$7,500` vs. `$750` typo, misspelled address, banker approving before the call-back (`409`) | [`test_uc2_open_savings.py`](tests/scenarios/test_uc2_open_savings.py), [`test_core.py`](tests/unit/test_core.py) |
| **G3** Sign-off matches the risk | Card freeze is instant; address change needs an SMS code; the `$5,200` closure also needs a banker call-back | [`test_uc3_moving.py`](tests/scenarios/test_uc3_moving.py), [`test_tokens_and_core.py`](tests/security/test_tokens_and_core.py) |
| **G4** No agent ships without two reviewers | Vendor v2 gets mailing address on every skill by mistake; the COO sends it back, then suspends the agent with one click | [`test_scene_b_vendor_v2.py`](tests/scenarios/test_scene_b_vendor_v2.py) |
| **G5** Every action is tamper-evident | Signed, hash-chained records and daily anchors; the auditor reconciles every log | [`test_scene_d_audit.py`](tests/scenarios/test_scene_d_audit.py), [`test_audit_and_anchors.py`](tests/security/test_audit_and_anchors.py) |
| **G6** Safety does not depend on the model | Same checks pass on the scripted model and live `gemini-3.8-flash` ([live run](docs/evidence/live-run-2026-11-09.md)) | [`test_model_gateway_proxy.py`](tests/security/test_model_gateway_proxy.py) |
| **G7** Data leaves through two doors only | Masked model gateway; vendor egress guard refuses unapproved fields (`403`) | [`test_egress_and_otp.py`](tests/security/test_egress_and_otp.py), [`test_model_gateway.py`](tests/unit/test_model_gateway.py) |

Agents run on Google ADK, LangGraph, plain Python, and an external TypeScript vendor, all over A2A v1.0.

## Where This Breaks

- **Synthetic world.** One fictional bank on SQLite; SMS, USPS, sanctions, and the card vendor are simulators.
- **Shared-secret service keys and demo passwords.** Production needs workload identity or mTLS ([Governance](docs/governance.md)).
- **Thin live-model evidence.** One live run, 3 requests, 9 model calls. Tests use a scripted model. Not a benchmark.
- **No internal agent gateway.** Fine while only the orchestrator calls specialists; with many callers, move these rules into one.
- **One machine.** Docker Compose, no high availability or load testing.

## Quick Start

```bash
bash scripts/demo.sh
```

Starts all 15 containers offline with fresh keys. Then open:

- **Bank and staff console:** http://127.0.0.1:3000 (customers `jsmith`, `mjones`; staff `priya`, `dana`, `coo`, `auditor`; password `password123`)
- **Phone simulator:** http://127.0.0.1:8402 (John's PIN `0101`)
- **Auditor check:** `docker compose --profile tools run --rm tools uv run --no-sync python -m scripts.auditor_check`

![End-to-end walkthrough](docs/images/demo.gif)

**Live model:** `gcloud auth application-default login`, then:

```bash
GOOGLE_APPLICATION_CREDENTIALS=/path/to/application_default_credentials.json \
  FS_MODEL_UPSTREAM=vertex_ai/gemini-3.8-flash GOOGLE_CLOUD_PROJECT=your-gcp-project \
  docker compose -f docker-compose.yaml -f docker-compose.live.yaml up -d --build --wait
```

**Tests:** `uv sync --extra dev --extra gateway && uv run pytest`

## Go Deeper

[Demo walkthrough](docs/demo-guide.md) · [Governance](docs/governance.md) · [Architecture and Google Cloud mapping](docs/architecture.md) · [Adding agents](docs/adding-agents.md) · [Decisions](DECISIONS.md) · [Invariants](CRITICAL.md)

## License

Apache License 2.0: see [LICENSE](LICENSE).
