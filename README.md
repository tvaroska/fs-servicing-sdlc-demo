# FS Servicing — Multi-Agent Banking Service Requests

A reference platform where retail banking customers describe what they need in plain language — or pick a dynamically generated service form — and specialized AI agents validate, enrich, and process the request over **A2A Protocol v1.0**.

> *"I moved to 742 Evergreen Ter, Springfield, IL 62704. Please update my address starting March 1st."*

The Command Agent understands the intent, extracts structured details, resolves typos or missing postal fields, enforces human-in-the-loop approval on high-risk account changes, and routes execution to independent specialist agents.

## Why It Matters

Banking service operations are traditionally slow, siloed, and error-prone: customers wait in queues or hunt through rigid forms while back-office staff re-key details across disconnected systems. `fs-servicing` demonstrates how to replace manual handoffs with a safe, extensible multi-agent architecture:

- **Faster resolution** — routine servicing requests complete in a single conversational turn or structured form submission.
- **Two-phase data enrichment** — incomplete or misspelled addresses (e.g., *"742 Evrgreen Ter, Springfeld"*) are standardized via USPS Address Validation and confirmed with the customer before execution.
- **Risk-gated safety** — low-risk requests (`address_change`, `mail_hold`) execute automatically once complete, while high-risk requests (`open_new_account`, `close_account`) pause and present an editable approval card in chat.
- **Polyglot & plug-and-play** — Google ADK agents and compiled LangGraph `StateGraph` agents coexist behind uniform A2A v1.0 Agent Cards and self-register with a central Agent Registry.

Read [Key Concepts](docs/concepts.md) for a plain-language overview or [Architecture](docs/architecture.md) for the engineering deep-dive.

## Specialist Agents

| Service | Port | Framework | Risk | What It Does |
| :--- | :--- | :--- | :--- | :--- |
| **Address Change** | `8201` | Google ADK + USPS v3 | `low` | Validates addresses and runs two-phase `needs_confirmation` postal enrichment |
| **Mail Hold** | `8202` | LangGraph (`StateGraph`) | `low` | Pauses mail delivery for a validated `1–90` day date window |
| **Open New Account** | `8203` | LangGraph (`StateGraph`) | `high` | Opens a checking or savings account (`USD 25` minimum initial deposit) |
| **Close Account** | `8204` | LangGraph (`StateGraph`) | `high` | Closes an existing account with reason & optional transfer target validation |

> **Showcase Disclaimer:** This repository is a reference architecture using simulated banking records, mock customer logins (`config/customers.yaml`), and local SQLite state. It is not connected to real financial institutions.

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

# 3. Start all 8 services (Registry, 4 Execution Agents, Command Agent, Gateway, Web UI)
bash scripts/run_all.sh
```

Open `http://localhost:3000` and sign in with `jsmith` / `password123` (see the [Demo Guide](docs/demo-guide.md) for step-by-step walkthroughs). You can also run the full stack in containers via `docker compose up --build`.

### Lint & Test (100% Offline)

```bash
uv run ruff check --no-cache .
uv run pytest -v
```

## Architecture at a Glance

```
Customer Channels (Web UI :3000, Slack, Email, SMS)
        |
        v
Channel Gateway (:8300, FastAPI)
  - identity resolution & session routing
        |
        |  A2A v1.0 (SendMessage JSON-RPC)
        v
Command Agent (:8100, Google ADK + gemini-3.8-flash)      Agent Registry (:8000, FastAPI)
  - dynamic tool synthesis from Agent Cards  ---------->    - POST /agents/register
  - high-risk approval gate (before_tool_callback)          - POST /agents/{name}/heartbeat
        |                                                   - GET  /agents?status=available
        |  A2A v1.0 (SendMessage JSON-RPC)                         ^
        +-------------------+------------------+-------------------+
        |                   |                  |                   |
        v                   v                  v                   | self-register
  Address Change       Mail Hold        Open / Close Account ------+ + 30s heartbeat
  (:8201, ADK)      (:8202, LangGraph)  (:8203/:8204, LangGraph)
```

## Project Structure

```
agents/              # Backend microservices
  common/            # A2A v1.0 server helpers, models, SQLite storage, OpenTelemetry
  registry/          # Agent Registry (:8000)
  gateway/           # Channel Gateway (:8300) — identity, session router, A2A v1.0 client
  command/           # Command Agent (:8100) — Google ADK orchestrator
  address_change/    # Address Change specialist (:8201) + USPS v3 enrichment
  mail_hold/         # Mail Hold specialist (:8202) — LangGraph StateGraph
  new_account/       # Open New Account specialist (:8203) — LangGraph StateGraph
  close_account/     # Close Account specialist (:8204) — LangGraph StateGraph
config/              # Synthetic customer seed data & multi-channel identity map
ui/                  # Next.js 16 + React 19 + Tailwind v4 Web UI (GM3 Light tokens)
docs/                # Architecture, concepts, enrichment, demo walkthrough, roadmap
tests/               # Offline unit, A2A integration, enrichment, & hygiene test suite
```

## Key Technologies

- **[Google ADK](https://google.github.io/adk-docs/)** (`google-adk[a2a]`) — Conversational orchestrator and tool runtime
- **[LangGraph](https://langchain-ai.github.io/langgraph/)** (`langgraph`) — Compiled `StateGraph` execution workflows
- **[A2A Protocol v1.0](https://a2a-protocol.org/)** (`a2a-sdk`) — Standard JSON-RPC inter-agent communication & Agent Cards
- **Gemini platform** (`gemini-3.8-flash`) — Intent classification, slot extraction, and multi-turn clarification
- **OpenTelemetry** — Distributed W3C trace propagation and metrics (`none`, `console`, or `otlp` exporter)
- **FastAPI & Next.js** — Registry/Gateway HTTP services and dynamic schema-driven Web UI

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GOOGLE_CLOUD_PROJECT` | _(required for live chat)_ | Google Cloud project for the Gemini platform |
| `GOOGLE_CLOUD_LOCATION` | `global` | Google Cloud location for Gemini model calls |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Model identifier used by Google ADK agents |
| `REGISTRY_URL` | `http://localhost:8000` | Agent Registry base URL |
| `COMMAND_AGENT_URL` | `http://localhost:8100` | Command Agent base URL |
| `OTEL_EXPORTER` | `none` | Telemetry exporter: `none`, `console`, or `otlp` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:4318` | OTLP HTTP collector endpoint when `OTEL_EXPORTER=otlp` |
| `USPS_CLIENT_ID` / `USPS_CLIENT_SECRET` | _(optional)_ | USPS Addresses v3 OAuth credentials for live postal enrichment |

## Documentation

| Document | Audience | Description |
| :--- | :--- | :--- |
| [Key Concepts](docs/concepts.md) | Everyone | Plain-language guide to agents, risk gates, and enrichment |
| [Demo Guide](docs/demo-guide.md) | Everyone | Step-by-step walkthrough with screenshots and `curl` examples |
| [Architecture](docs/architecture.md) | Engineers | Deep-dive into components, A2A v1.0 lifecycles, and OpenTelemetry |
| [Specification](docs/spec.md) | Engineers | Functional and data model specification |
| [Enrichment Design](docs/enrichment.md) | Engineers | Two-phase `needs_confirmation` protocol and multi-session routing |
| [Adding Agents](docs/adding-agents.md) | Engineers | How to build and register a new specialist agent |
| [Roadmap](docs/roadmap.md) | Engineers | Planned channel adapters, storage backends, and UI extensions |

## License

Apache License 2.0 — see [LICENSE](LICENSE).
