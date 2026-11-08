# AGENTS.md — FS Servicing (`fs-servicing`)

Multi-agent retail banking servicing reference architecture combining **Google ADK**, **LangGraph**, **A2A Protocol v1.0**, dynamic JSON Schema UI generation, and two-phase data enrichment.

Read [`CRITICAL.md`](CRITICAL.md) for hard invariants and [`DECISIONS.md`](DECISIONS.md) for architectural context before modifying services or contracts.

## 1. Service Topology

| Service | Module | Framework | Port | Risk | Role |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Agent Registry** | `agents.registry.server` | FastAPI | `8000` | — | Self-registration, 30s heartbeats, `GET /agents` discovery |
| **Command Agent** | `agents.command.server` | Google ADK (`LlmAgent`) | `8100` | — | Conversational orchestrator (`gemini-3.8-flash`), dynamic tool builder, risk approval gate |
| **Address Change** | `agents.address_change.server` | Google ADK + USPS v3 | `8201` | `low` | Address validation + two-phase `needs_confirmation` enrichment |
| **Mail Hold** | `agents.mail_hold.server` | LangGraph (`StateGraph`) | `8202` | `low` | Mail delivery hold pipeline (`1–90` day range validation) |
| **Open New Account** | `agents.new_account.server` | LangGraph (`StateGraph`) | `8203` | `high` | Checking/savings opening pipeline (`USD 25` minimum deposit) |
| **Close Account** | `agents.close_account.server` | LangGraph (`StateGraph`) | `8204` | `high` | Account closure & balance-transfer validation pipeline |
| **Channel Gateway** | `agents.gateway.server` | FastAPI | `8300` | — | Identity resolution (`config/identity.yaml`), thread/session routing, A2A v1.0 ingress |
| **Web UI** | `ui/` | Next.js 16 + React 19 | `3000` | — | Customer Chat + dynamic Registry-driven Service Forms ([`.stitch/DESIGN.md`](.stitch/DESIGN.md)) |

## 2. Canonical Commands

```bash
# Install Python dependencies (Python >= 3.12)
uv sync --extra dev

# Lint & run full offline test suite (zero GCP or USPS credentials required)
uv run ruff check --no-cache .
PYTHONDONTWRITEBYTECODE=1 uv run pytest -p no:cacheprovider -v

# Start all backend + frontend services locally
cp .env.example .env
cp ui/.env.local.example ui/.env.local
bash scripts/run_all.sh

# Build & run via Docker Compose
docker compose up --build
```

## 3. Documentation Map

- [`CRITICAL.md`](CRITICAL.md) — Non-negotiable protocol, security, schema, and hygiene invariants
- [`DECISIONS.md`](DECISIONS.md) — Architecture Decision Records (`ADR-001` through `ADR-005`)
- [`.stitch/DESIGN.md`](.stitch/DESIGN.md) — Tier-2 Showcase UI visual contract (`GM3` Light semantic CSS tokens)
- [`docs/concepts.md`](docs/concepts.md) — Plain-language overview of agents, risk levels, and enrichment
- [`docs/demo-guide.md`](docs/demo-guide.md) — Walkthrough with sample customer prompts and screenshots
- [`docs/architecture.md`](docs/architecture.md) — Component internals, A2A v1.0 lifecycles, and OpenTelemetry spans
- [`docs/spec.md`](docs/spec.md) — End-to-end functional and data model specification
- [`docs/enrichment.md`](docs/enrichment.md) — Two-phase `needs_confirmation` enrichment & multi-session design
- [`docs/adding-agents.md`](docs/adding-agents.md) — Step-by-step guide to adding a new plug-and-play agent
- [`docs/roadmap.md`](docs/roadmap.md) — Planned adapters and platform extensions
