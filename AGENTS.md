# AGENTS.md - FS Servicing (`fs-servicing`)

Governed multi-agent retail banking servicing reference architecture (**Springfield Savings**) combining **Google ADK**, **LangGraph**, **plain Python**, and **TypeScript** agents over **A2A Protocol v1.0** with Ed25519 identity/approval JWS tokens (`x-fs-identity`, `x-fs-approval`), two outbound doors (`model-gateway` and `egress`), per-specialist Docker network zones, an external SMS phone simulator (`:8402`), and a tamper-evident audit ledger.

Read [`CRITICAL.md`](CRITICAL.md) for hard invariants and [`DECISIONS.md`](DECISIONS.md) (`ADR-001`-`ADR-012`) before modifying services or contracts.

## 1. Service Topology (15 Runtime Services)

| Service | Module / Dir | Framework | Port | Risk | Role |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Control Plane** | `bank.control_plane.server` | FastAPI + SQLAlchemy Core | `8000` | n/a | Declarative `policy.yaml`, dual-approved catalog, 6-digit OTP, `x-fs-approval` JWS tokens, Priya's queue |
| **Records Service** | `bank.records.server` | FastAPI + SQLAlchemy Core | `8010` | n/a | Separate append-only hash-chained & Ed25519-signed ledger, call logs, notices, read-only anchor verification, auditor scorecard |
| **Anchor Writer** | `scripts.anchor_writer` | Python daemon | n/a | n/a | Periodically fetches chain head from `records` and appends `anchor_writer.ed25519`-signed checkpoints to `data/anchors/anchors.log` |
| **Core Banking** | `bank.core.server` | FastAPI + SQLAlchemy Core | `8020` | n/a | Customer accounts/cards, opaque handles, dual-header + JWS verification, `(jti, step)` idempotent mutations |
| **Egress Guard** | `bank.egress.server` | FastAPI + `httpx` | `8030` | n/a | Route-scoped allowlists (`egress.yaml`), catalog/scope check (`403` on unapproved fields), `vcall_<ulid>` correlation, SMS/USPS proxy |
| **Orchestrator** | `bank.orchestrator.server` | Google ADK (`LlmAgent`) | `8100` | n/a | Per-customer `ServicingToolset`, `plan_order` step queue, 10-min OTP reuse, deterministic templates |
| **Address Change** | `specialists.address_change.server` | Google ADK (`LlmAgent`) | `8201` | `medium` | Address validation (`FixtureVerifier` / `UspsVerifier`), unit/PO-Box follow-ups, old-address notice |
| **Mail Hold** | `specialists.mail_hold.server` | Plain Python (`ServicingAgentExecutor`) | `8202` | `low` | Deterministic `1-90` day future mail hold validation and execution |
| **Open Account** | `specialists.open_account.server` | LangGraph (`StateGraph` + `InMemorySaver`) | `8203` | `high` | Eligibility, sanctions check, `savings-v1` disclosure, `$7500` typo hint, checkpoint resume |
| **Close Account** | `specialists.close_account.server` | Google ADK (`Workflow` + `FunctionNode`) | `8204` | `high` | Balance transfer, account closure, and debit card cancellation with transfer reversal compensation |
| **Channel Service** | `bank.channel.server` | FastAPI + A2A v1.0 client | `8300` | n/a | Verified `x-fs-identity` ingress, 30-min conversation store, consent/OTP forwarding, handoffs |
| **Card Vendor** | `vendor/card_services/` | TypeScript (`@a2a-js/sdk` + `jose`) | `8401` | `low`/`medium` | External card processor serving signed Agent Cards (`v1` `freeze_card`, `v2` `replace_card`) & `/reconciliation` |
| **Phone Simulator** | `vendor/phone_simulator/` | FastAPI carrier SMS simulator | `8402` | n/a | External out-of-band mobile device UI receiving SMS OTP codes via `egress` |
| **Model Gateway** | `model_gateway/` | LiteLLM Proxy | `4000` | n/a | `fs-default` alias, per-agent keys, PAN/account/`CUST*` masking, `RecordsLoggerCallback`, offline `scripted/fs-default` LLM |
| **Web UI + BFF** | `ui/` | Next.js 16 + React 19 | `3000` | n/a | Ed25519 session BFF (`jose` + `bcryptjs`), customer chat/forms/notices, `/staff/{queue,catalog,auditor}` ([`.stitch/DESIGN.md`](.stitch/DESIGN.md)) |

## 2. Canonical Commands

```bash
# Install Python, Vendor, and UI dependencies
uv sync --extra dev --extra gateway
(cd vendor/card_services && npm ci)
(cd ui && npm ci)

# Lint, type-check & run full offline Python + contract test suite
uv run ruff check --no-cache .
uv run mypy bank specialists model_gateway scripts tests vendor/phone_simulator
PYTHONDONTWRITEBYTECODE=1 uv run pytest -p no:cacheprovider -v

# Zero-Docker < 10 s side-by-side takeover replay CLI
uv run python -m scripts.demo_cli

# Vendor & UI checks
(cd vendor/card_services && npm run typecheck && npm test && npm run build)
(cd ui && npm run lint && npx tsc --noEmit && npm test && npm run build)

# Start local process stack or full offline Docker Compose stack
bash scripts/run_all.sh
bash scripts/demo.sh

# Run the auditor cross-log & chain verification check
uv run python -m scripts.auditor_check --records-url http://localhost:8010
```

## 3. Documentation Map

- [`README.md`](README.md): ~700-word front page: locked 1-sentence identity, 16:9 rules-in-the-agent vs rules-in-code contrast card, "Why not let the agent enforce it?" table, 7 promises linked to tests (`G1`-`G7`), "Where this breaks" limits, and quick start (real vs. simulated + Google Cloud mapping live in `docs/architecture.md` §4)
- [`CRITICAL.md`](CRITICAL.md): Six non-negotiable security, governance, and hygiene invariants (`<= 5 KB`)
- [`DECISIONS.md`](DECISIONS.md): Architecture Decision Records (`ADR-001` through `ADR-012`, `<= 25 KB`)
- [`docs/governance.md`](docs/governance.md): Governance promises, declarative policy, catalog dual-approval, two outbound doors, shared-secret demo trade-off, and auditor check
- [`docs/architecture.md`](docs/architecture.md): Zoned network architecture diagram, servicing protocol v1, and UC1/UC2/UC3 Mermaid sequence diagrams
- [`docs/demo-guide.md`](docs/demo-guide.md): Step-by-step walkthrough of UC1-UC3 and Trust Scenes A-D with screenshots
- [`docs/adding-agents.md`](docs/adding-agents.md): Guide to adding internal Python specialists and external signed vendor agents
- [`docs/roadmap.md`](docs/roadmap.md): Milestone and backlog tracker (`archive/roadmap-history.md` holds shipped passes)
- [`design/story.md`](design/story.md) & [`design/build-plan.md`](design/build-plan.md): Approved narrative specification and build contracts
- [`.stitch/DESIGN.md`](.stitch/DESIGN.md): Showcase UI visual contract (`GM3` Light semantic CSS tokens)
