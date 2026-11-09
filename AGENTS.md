# AGENTS.md — FS Servicing (`fs-servicing`)

Multi-agent retail banking servicing reference architecture combining **Google ADK**, **LangGraph** (Open Account returning in Pass C), **A2A Protocol v1.0**, cryptographic identity and approval JWS tokens, and tamper-evident audit logging.

Read [`CRITICAL.md`](CRITICAL.md) for hard invariants and [`DECISIONS.md`](DECISIONS.md) for architectural context before modifying services or contracts.

## 1. Service Topology (Pass B Stack)

| Service | Module | Framework | Port | Risk | Role |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Records Service** | `bank.records.server` | FastAPI + SQLAlchemy Core | `8400` | — | Append-only hash-chained & Ed25519-signed audit ledger, notices, and anchors |
| **Control Plane** | `bank.control_plane.server` | FastAPI + SQLAlchemy Core | `8000` | — | Declarative `policy.yaml`, persistent catalog, 6-digit OTP, approval JWS tokens, Priya's queue |
| **Core Banking** | `bank.core.server` | FastAPI + SQLAlchemy Core | `8500` | — | Customer accounts/cards, opaque handles, dual-header JWS check, `(jti, step)` idempotent mutations |
| **Orchestrator** | `bank.orchestrator.server` | Google ADK (`LlmAgent`) | `8100` | — | Per-customer `ServicingToolset`, `plan_order` step queue, and deterministic templates |
| **Channel Service** | `bank.channel.server` | FastAPI + A2A v1.0 | `8300` | — | Verified `x-fs-identity` ingress, 30-min conversation store, consent/OTP forwarding |
| **Address Change** | `specialists.address_change.server` | Google ADK (`LlmAgent`) | `8201` | `medium` | Address validation (`FixtureVerifier` / `UspsVerifier`) + unit/PO-Box clarification |
| **Mail Hold** | `specialists.mail_hold.server` | Plain Python (`ServicingAgentExecutor`) | `low` | Mail delivery hold pipeline (`1–90` day range validation) |
| **Close Account** | `specialists.close_account.server` | Google ADK (`Workflow` + `FunctionNode`) | `8204` | `high` | Balance transfer, account closure, and debit card cancellation with transfer compensation |
| **Model Gateway** | `model_gateway` | LiteLLM Proxy | `4000` | — | Single `fs-default` alias, per-agent static keys, PAN/account masking, scripted offline replay |
| **Web UI + BFF** | `ui/` | Next.js 16 + React 19 | `3000` | — | Ed25519 identity BFF (`jose` + `bcryptjs`), approval card, phone/mail panels, Priya's queue ([`.stitch/DESIGN.md`](.stitch/DESIGN.md)) |

## 2. Canonical Commands

```bash
# Install Python dependencies (Python >= 3.12)
uv sync --extra dev

# Lint, type-check & run full offline test suite (zero GCP or USPS credentials required)
uv run ruff check --no-cache .
uv run mypy bank specialists model_gateway scripts tests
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
- [`DECISIONS.md`](DECISIONS.md) — Architecture Decision Records (`ADR-001` through `ADR-010`)
- [`.stitch/DESIGN.md`](.stitch/DESIGN.md) — Tier-2 Showcase UI visual contract (`GM3` Light semantic CSS tokens)
- [`docs/concepts.md`](docs/concepts.md) — Plain-language overview of agents, risk levels, and enrichment
- [`docs/demo-guide.md`](docs/demo-guide.md) — Walkthrough with sample customer prompts and screenshots
- [`docs/architecture.md`](docs/architecture.md) — Component internals, A2A v1.0 lifecycles, and OpenTelemetry spans
- [`docs/spec.md`](docs/spec.md) — End-to-end functional and data model specification
- [`docs/enrichment.md`](docs/enrichment.md) — Two-phase `needs_confirmation` enrichment & multi-session design
- [`docs/adding-agents.md`](docs/adding-agents.md) — Step-by-step guide to adding a new plug-and-play agent
- [`docs/roadmap.md`](docs/roadmap.md) — Build plan pass tracker (`Day-1 Spike`, `Pass A`, `Pass B`, `Pass C`, `Pass D`)
