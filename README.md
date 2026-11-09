# FS Servicing — Governed Multi-Agent Banking Servicing

A reference platform demonstrating how a community bank (**Springfield Savings**) runs customer servicing across **Google ADK**, **LangGraph (`StateGraph`)**, and external vendor agents over **A2A Protocol v1.0** — with cryptographic identity binding, risk-tiered human approval, and a verifiable audit trail.

> *"I'm moving to 742 Evergreen Ter, Springfield, IL 62704 on March 15. Please update my address, hold my mail for two weeks starting March 1, and close my checking account ending in 1001 and move what's left to my savings."*

Read the [Story](design/story.md) for the end-to-end user journeys and governance scenarios, the [Build Plan](design/build-plan.md) for technical contracts, and the [Pass Tracker](docs/roadmap.md) for current implementation progress.

## Implementation Status (Pass B Complete — Spine & Use Case 3)

The repository is undergoing a four-pass architecture upgrade ([Pass Tracker](docs/roadmap.md)). Below is the live status of each subsystem and regression gate:

| Area | Current State (Pass B Complete) | Target Pass |
| :--- | :--- | :--- |
| **Model Gateway Spike (`ADR-006`)** | **Verified**: ADK `LiteLlm` → LiteLLM proxy → live `gemini-3.8-flash` on the Gemini platform preserves `thought_signature` across a 3-step tool chain and follow-up turn (`scripts/spike_thought_signatures.py`) | Complete (Day-1 Spike) |
| **Specialist Input & Money Hygiene (`P6`, `P7`, `C1`)** | **Real**: `Decimal` currency validation rejecting `NaN`/`Inf`/negative/boolean deposits (`P7`), account ownership checks against `config/customers.yaml` on closure (`P6`), and `https://apis.usps.com` + `(city & state) \| zip_code` local validation (`C1`) | Complete (Pass A & B) |
| **Quality & Type Gates** | **Real**: Locked `uv.lock`, full Ruff lint (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`), `mypy` type checking across `bank/`, `specialists/`, `model_gateway/`, `scripts/`, `tests/`, and offline `pytest` regression + unit + scenario suites (legacy `agents/` removed) | Complete (Pass A & B) |
| **Contracts, Signed Ledger, Control Plane & Core Banking (`bank/{common,records,control_plane,core}`)** | **Real**: Random `0600` Ed25519 & static keys (`scripts/gen_keys.py`, fail-closed loaders), identity/approval JWS, `StorageBackend` (`InMemoryBackend` + `SqlBackend` on SQLAlchemy 2.0 Core), signed hash-chained ledger (`:8400`), policy/catalog/OTP/approvals (`:8000`) + deploy-time registration (`scripts/register_agents.py`), and core banking (`:8500`) with `(jti, step)` idempotency | Complete (Pass B Steps 1–4) |
| **Channel, Orchestrator, UC3 Specialists & Model Gateway (`P1–P10`, `C1–C2`, `UC3`)** | **Real**: Conversation store (`:8300`), ADK `LlmAgent` orchestrator (`:8100`) with `ServicingToolset`, ADK `LlmAgent` `address_change` (`:8201`), plain Python `mail_hold` (`:8202`), ADK `Workflow` `close_account` (`:8204`) with transfer compensation, LiteLLM `model_gateway` (`:4000`), and in-process `test_uc3_moving.py` + all 12 regression tests exercising `bank/` and `specialists/` | Complete (Pass B Steps 5–8) |
| **Web UI BFF, Staff Console & Compose Networks v1 (`ui/`, `docker-compose.yaml`)** | **Real**: Next.js BFF signing Ed25519 identity tokens (`jose` + `bcryptjs`, `httpOnly` cookie), approval card with consent + 6-digit OTP entry (tries left + 10-min reuse window), simulated phone & mail panels, Priya's queue (`/staff/queue`) with call-back gate, and `docker-compose.yaml` network isolation v1 | Complete (Pass B Steps 9–10) |
| **Egress Guard, Polyglot Vendor Agent (TypeScript), Open Account & Catalog Governance UI** | **Next**: `bank/egress`, `vendor/card_services` (`@a2a-js/sdk`), multi-turn savings opening (`specialists/open_account` — Open Account returns in Pass C with LangGraph `StateGraph` + `InMemorySaver` checkpoint recovery), and dual-approver catalog & kill switch UI | Pass C |
| **Tamper-Evident Audit Verifier & Scripted Screenshots** | **Planned**: `scripts/auditor_check.py` completeness/tamper check, consolidated docs, and scripted Playwright screenshot capture | Pass D |

### Active Regression Suite (`tests/regression/test_review_defects.py`)

Every row exercises `bank/` and `specialists/` directly (zero legacy `agents.*` imports remain):

| ID | Defect | Pass B Status |
| :--- | :--- | :--- |
| `P1` | Multi-turn chat loses context after turn 1 completes (`bank.channel` → `bank.orchestrator`) | **Passing** (Pass B) |
| `P2` | LLM-visible `customer_id` parameter allows model to pick target customer; core refuses cross-customer access | **Passing** (Pass B) |
| `P3` | Form submission `form_data` can override `customer_id` | **Passing** (Pass B) |
| `P4` | Specialist validation errors surface as the literal string `"error"` | **Passing** (Pass B) |
| `P5` | Unhandled specialist error (`-32603`) reported as `"Request processed"` | **Passing** (Pass B) |
| `P6` | Closing a nonexistent or unowned account succeeds (`bank.core`) | **Passing** (Pass B) |
| `P7` | `NaN`, `Infinity`, negative, or boolean money amounts accepted (`bank.common.money`) | **Passing** (Pass B) |
| `P8` | Stale `pending_approval` in session state re-triggers approval card | **Passing** (Pass B) |
| `P9` | LLM timeout returns `status="completed"` with empty response `""` | **Passing** (Pass B) |
| `P10` | Synchronous `httpx.Client` tool calls run on the event-loop thread | **Passing** (Pass B) |
| `C1` | Wrong default USPS host and missing `(city & state) \| zip_code` check (`specialists.address_change`) | **Passing** (Pass B) |
| `C2` | Catalog survives control plane restart (`SqlBackend` + deploy-time `scripts.register_agents`) | **Passing** (Pass B) |

## Services & Specialist Agents (Pass B Topology)

| Service | Port | Framework | Risk | What It Does |
| :--- | :--- | :--- | :--- | :--- |
| **Records Service** | `8400` | FastAPI + Ed25519 hash chain | — | Append-only tamper-evident audit ledger, model/outside call logs, and customer SMS/mail notices |
| **Control Plane** | `8000` | FastAPI + SQLAlchemy Core | — | Declarative policy engine, persistent agent catalog, 6-digit OTP verification, approval JWS tokens, and Priya's queue |
| **Core Banking** | `8500` | FastAPI + SQLAlchemy Core | — | Seeded customer accounts/cards, opaque handles, dual-header JWS verification, and `(jti, step)` idempotent mutations |
| **Orchestrator** | `8100` | Google ADK (`LlmAgent`) | — | Per-customer `ServicingToolset`, `plan_order` step queue (`address_change → mail_hold → close_account`), and deterministic templates |
| **Channel Service** | `8300` | FastAPI + A2A client | — | Verified `x-fs-identity` ingress, 30-min conversation store, consent/OTP forwarding, and BFF proxy routes |
| **Address Change** | `8201` | Google ADK (`LlmAgent`) + USPS v3 | `medium` | Validates addresses via `FixtureVerifier`/`UspsVerifier` and runs unit/PO-Box clarification + OTP step-up |
| **Mail Hold** | `8202` | Plain Python (`ServicingAgentExecutor`) | `low` | Pauses mail delivery for a validated `1–90` day date window |
| **Close Account** | `8204` | Google ADK (`Workflow` + `FunctionNode`) | `high` | Transfers remaining balance, closes the account, and cancels linked debit card with compensation on failure |
| **Open New Account** | `8203` | LangGraph (`StateGraph`) | `high` | *Returns in Pass C*: multi-turn savings account opening with sanctions check, disclosure consent, and `InMemorySaver` checkpoint recovery |
| **Web UI + BFF** | `3000` | Next.js 16 + React 19 + `jose` | — | Ed25519 identity BFF, customer chat with approval card & OTP entry, simulated phone/mail panels, and Priya's queue (`/staff/queue`) |

> **Showcase Disclaimer:** This repository is a reference architecture using synthetic customer records (`config/customers.yaml`). It is not connected to real financial institutions.

## Quick Start

### Prerequisites

- **Python 3.12+** with [uv](https://docs.astral.sh/uv/)
- **Node.js 22+** with `npm` (for the Next.js Web UI)
- **Google Cloud project** enabled for the **Gemini platform** (`gemini-3.8-flash`) when running live conversational chat (the full `pytest` suite runs 100% offline with zero cloud credentials)

### Install & Run Locally

```bash
# 1. Configure environment templates and generate local keys
cp .env.example .env
cp ui/.env.local.example ui/.env.local
uv run python -m scripts.gen_keys

# 2. Install Python & UI dependencies
uv sync --extra dev
(cd ui && npm install)

# 3. Start all services (records, control-plane, core, specialists, orchestrator, channel, UI)
bash scripts/run_all.sh
```

Open `http://localhost:3000` and sign in as customer `jsmith` / `password123` (or staff `priya` / `password123` for `/staff/queue`).

### Lint, Type-Check & Test (100% Offline)

```bash
uv run ruff check --no-cache .
uv run mypy bank specialists model_gateway scripts tests
uv run pytest -v
```

## Project Structure

```
bank/                # Core banking platform & governance services
  common/            # Ed25519 identity & approval JWS, Decimal money, SQLAlchemy Core StorageBackend, A2A server
  records/           # Append-only hash-chained & Ed25519-signed audit ledger (:8400)
  control_plane/     # Policy evaluator, persistent catalog, OTP challenges, approvals, and staff queue (:8000)
  core/              # Simulated core banking with opaque handles and (jti, step) idempotency (:8500)
  channel/           # Customer conversation store, A2A orchestrator client, and verified ingress (:8300)
  orchestrator/      # Google ADK LlmAgent, ServicingToolset, plan_order queue, and templates (:8100)
specialists/         # A2A v1.0 specialist agents (Open Account returns in Pass C)
  address_change/    # Google ADK LlmAgent + FixtureVerifier / UspsVerifier (:8201)
  mail_hold/         # Plain Python ServicingAgentExecutor (:8202)
  close_account/     # Google ADK Workflow + FunctionNode with transfer reversal compensation (:8204)
model_gateway/       # LiteLLM proxy config, PAN/account masking, custom auth, and offline scripted provider (:4000)
config/              # Synthetic customer & staff bcrypt records, declarative policy.yaml, and scripted_model fixtures
design/              # Narrative specification (story.md) & technical contracts (build-plan.md)
scripts/             # Key generator (gen_keys.py), deploy-time registrar (register_agents.py), launcher (run_all.sh)
ui/                  # Next.js 16 + React 19 BFF signing Ed25519 identity tokens, approval card, phone/mail panels, staff queue
docs/                # Architecture, concepts, enrichment, demo walkthrough, pass tracker
tests/               # Offline unit, scenario (test_uc3_moving.py), regression (P1-P10, C1-C2), & hygiene tests
```

## Documentation

| Document | Audience | Description |
| :--- | :--- | :--- |
| [Story](design/story.md) | Everyone | Narrative specification for Springfield Savings (UC1–UC3 & trust scenes) |
| [Build Plan](design/build-plan.md) | Engineers | Target contracts, schemas, and four-pass implementation plan |
| [Pass Tracker](docs/roadmap.md) | Engineers | Pass-by-pass status and exit criteria (`Day-1 Spike`, `A`, `B`, `C`, `D`) |
| [Key Concepts](docs/concepts.md) | Everyone | Plain-language guide to agents, risk gates, and enrichment |
| [Demo Guide](docs/demo-guide.md) | Everyone | Step-by-step walkthrough with screenshots and `curl` examples |
| [Architecture](docs/architecture.md) | Engineers | Deep-dive into components, A2A v1.0 lifecycles, and OpenTelemetry |
| [Specification](docs/spec.md) | Engineers | Functional and data model specification |
| [Enrichment Design](docs/enrichment.md) | Engineers | Two-phase `needs_confirmation` protocol and multi-session routing |
| [Adding Agents](docs/adding-agents.md) | Engineers | How to build and register a new specialist agent |

## License

Apache License 2.0 — see [LICENSE](LICENSE).
