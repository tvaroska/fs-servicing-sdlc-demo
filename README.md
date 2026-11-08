# FS Servicing — Governed Multi-Agent Banking Servicing

A reference platform demonstrating how a community bank (**Springfield Savings**) runs customer servicing across **Google ADK**, **LangGraph (`StateGraph`)**, and external vendor agents over **A2A Protocol v1.0** — with cryptographic identity binding, risk-tiered human approval, and a verifiable audit trail.

> *"I'm moving to 742 Evergreen Ter, Springfield, IL 62704 on March 15. Please update my address, hold my mail for two weeks starting March 1, and close my checking account ending in 1001 and move what's left to my savings."*

Read the [Story](design/story.md) for the end-to-end user journeys and governance scenarios, the [Build Plan](design/build-plan.md) for technical contracts, and the [Pass Tracker](docs/roadmap.md) for current implementation progress.

## Implementation Status (Pass B Checkpoint — Steps 1–8 Complete)

The repository is undergoing a four-pass architecture upgrade ([Pass Tracker](docs/roadmap.md)). Below is the live status of each subsystem and regression gate:

| Area | Current State (Pass B Steps 1–8) | Target Pass |
| :--- | :--- | :--- |
| **Model Gateway Spike (`ADR-006`)** | **Verified**: ADK `LiteLlm` → LiteLLM proxy → live `gemini-3.8-flash` on the Gemini platform preserves `thought_signature` across a 3-step tool chain and follow-up turn (`scripts/spike_thought_signatures.py`) | Complete (Day-1 Spike) |
| **Specialist Input & Money Hygiene (`P6`, `P7`, `C1`)** | **Real**: `Decimal` currency validation rejecting `NaN`/`Inf`/negative/boolean deposits (`P7`), account ownership checks against `config/customers.yaml` on closure (`P6`), and `https://apis.usps.com` + `(city & state) \| zip_code` local validation (`C1`) | Complete (Pass A) |
| **Quality & Type Gates** | **Real**: Locked `uv.lock`, full Ruff lint (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`), `mypy` type checking, and offline `pytest` regression + unit + scenario suites | Complete (Pass A) |
| **Contracts, Signed Ledger, Control Plane & Core Banking (`bank/{common,records,control_plane,core}`)** | **Real**: Random `0600` Ed25519 & static keys (`scripts/gen_keys.py`, fail-closed loaders), identity/approval JWS, `StorageBackend` (`InMemoryBackend` + `SqlBackend` on SQLAlchemy 2.0 Core), signed hash-chained ledger (`:8010`), policy/catalog/OTP/approvals (`:8000`), and core banking (`:8020`) with `(jti, step)` idempotency | Complete (Pass B Steps 1–4) |
| **Channel, Orchestrator, UC3 Specialists & Model Gateway (`P1–P5`, `P8–P10`, `C2`, `UC3`)** | **Real**: Conversation store (`:8300`), ADK `LlmAgent` orchestrator (`:8100`) with `ServicingToolset`, ADK `LlmAgent` `address_change` (`:8201`), plain Python `mail_hold` (`:8202`), ADK `Workflow` `close_account` (`:8204`) with transfer compensation, LiteLLM `model_gateway` (`:4000`), and in-process `test_uc3_moving.py` + all 12 regression tests passing | Complete (Pass B Steps 5–8) |
| **Web UI BFF, Staff Console & Compose Networks v1** | **Next**: Next.js BFF signing Ed25519 identity tokens (`jose` + `bcryptjs`), approval card, OTP code entry, phone/mail panels, Priya's call-back gate, and `docker-compose.yaml` v1 | Pass B (Steps 9–10) |
| **Egress Guard, Polyglot Vendor Agent (TypeScript) & Catalog Governance UI** | **Planned**: `bank/egress` (`:8030`), `vendor/card_services` (`@a2a-js/sdk`), multi-turn savings opening (`specialists/open_account`), dual-approver catalog & kill switch UI | Pass C |
| **Tamper-Evident Audit Verifier & Scripted Screenshots** | **Planned**: `scripts/check_records.py` completeness/tamper check, consolidated docs, and scripted Playwright screenshot capture | Pass D |

### Active Regression Suite (`tests/regression/test_review_defects.py`)

| ID | Defect | Pass B Status |
| :--- | :--- | :--- |
| `P1` | Multi-turn chat loses context after turn 1 completes | **Passing** (Fixed in Pass B) |
| `P2` | LLM-visible `customer_id` parameter allows model to pick target customer | **Passing** (Fixed in Pass B) |
| `P3` | Form submission `form_data` can override `customer_id` | **Passing** (Fixed in Pass B) |
| `P4` | Specialist validation errors surface as the literal string `"error"` | **Passing** (Fixed in Pass B) |
| `P5` | Unhandled specialist error (`-32603`) reported as `"Request processed"` | **Passing** (Fixed in Pass B) |
| `P6` | Closing a nonexistent or unowned account succeeds | **Passing** (Fixed in Pass A) |
| `P7` | `NaN`, `Infinity`, negative, or boolean opening deposit accepted | **Passing** (Fixed in Pass A) |
| `P8` | Stale `pending_approval` in session state re-triggers approval card | **Passing** (Fixed in Pass B) |
| `P9` | LLM timeout returns `status="completed"` with empty response `""` | **Passing** (Fixed in Pass B) |
| `P10` | Synchronous `httpx.Client` tool calls run on the event-loop thread | **Passing** (Fixed in Pass B) |
| `C1` | Wrong default USPS host and missing `(city & state) \| zip_code` check | **Passing** (Fixed in Pass A) |
| `C2` | Specialists vanish after registry restart (404 on heartbeat) | **Passing** (Fixed in Pass B) |

## Specialist Agents (Current Topology)

| Service | Port | Framework | Risk | What It Does |
| :--- | :--- | :--- | :--- | :--- |
| **Address Change** | `8201` | Google ADK (`LlmAgent`) + USPS v3 | `medium` | Validates addresses via `FixtureVerifier`/`UspsVerifier` and runs unit/PO-Box clarification + OTP step-up |
| **Mail Hold** | `8202` | Plain Python (`ServicingAgentExecutor`) | `low` | Pauses mail delivery for a validated `1–90` day date window |
| **Open New Account** | `8203` | LangGraph (`StateGraph`) | `high` | Opens a checking or savings account (`Decimal("25.00")` minimum initial deposit; rebuilding in Pass C) |
| **Close Account** | `8204` | Google ADK (`Workflow` + `FunctionNode`) | `high` | Transfers remaining balance, closes the account, and cancels linked debit card with compensation on failure |

> **Showcase Disclaimer:** This repository is a reference architecture using synthetic customer records (`config/customers.yaml`). It is not connected to real financial institutions.

## Quick Start

### Prerequisites

- **Python 3.12+** with [uv](https://docs.astral.sh/uv/)
- **Node.js 22+** with `npm` (for the Next.js Web UI)
- **Google Cloud project** enabled for the **Gemini platform** (`gemini-3.8-flash`) when running live conversational chat (the full `pytest` suite runs 100% offline with zero cloud credentials)

### Install & Run Locally

```bash
# 1. Configure environment templates
cp .env.example .env
cp ui/.env.local.example ui/.env.local
# Edit .env to set GOOGLE_CLOUD_PROJECT=<your-gcp-project>

# 2. Install Python & UI dependencies
uv sync --extra dev
(cd ui && npm install)

# 3. Start all services
bash scripts/run_all.sh
```

Open `http://localhost:3000` and sign in with `jsmith` / `password123` (see the [Demo Guide](docs/demo-guide.md) for walkthroughs).

### Lint, Type-Check & Test (100% Offline)

```bash
uv run ruff check --no-cache .
uv run mypy agents tests
uv run pytest -v
```

## Project Structure

```
agents/              # Current backend services (migrating to bank/ and specialists/ in Pass B)
  common/            # A2A v1.0 server helpers, Decimal-validated models, OpenTelemetry
  registry/          # Agent Registry (:8000)
  gateway/           # Channel Gateway (:8300) — identity, session router, A2A v1.0 client
  command/           # Command Agent (:8100) — Google ADK orchestrator
  address_change/    # Address Change specialist (:8201) + USPS v3 enrichment
  mail_hold/         # Mail Hold specialist (:8202) — LangGraph StateGraph
  new_account/       # Open New Account specialist (:8203) — LangGraph StateGraph
  close_account/     # Close Account specialist (:8204) — LangGraph StateGraph
config/              # Synthetic customer seed data & multi-channel identity map
design/              # Narrative specification (story.md) & technical contracts (build-plan.md)
scripts/             # Local launchers and the Day-1 thought-signature spike script
ui/                  # Next.js 16 + React 19 + Tailwind v4 Web UI (GM3 Light tokens)
docs/                # Architecture, concepts, enrichment, demo walkthrough, pass tracker
tests/               # Offline unit, A2A integration, regression (P1-P10, C1-C2), & hygiene tests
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
