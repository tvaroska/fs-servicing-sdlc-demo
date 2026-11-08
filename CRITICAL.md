# CRITICAL.md — Hard Invariants (`fs-servicing`)

Every change to `fs-servicing` must preserve these six invariants:

1. **Uniform A2A v1.0 Inter-Service Transport (`ADR-001`)**
   - All Gateway -> Command Agent and Command Agent -> Execution Agent calls speak **A2A Protocol v1.0** (`SendMessage` JSON-RPC with `A2A-Version: 1.0` header and `/.well-known/agent-card.json` discovery, keeping `enable_v0_3_compat=True` for legacy v0.3 clients).
   - Never hardcode execution agent URLs in the Command Agent or Web UI; discover active agents dynamically from the Agent Registry (`GET /agents?status=available`).

2. **LLM Routes, Deterministic Code Validates & Executes (`ADR-002`, `ADR-004`)**
   - The Command Agent LLM classifies intent, extracts parameters, and formats responses, while deterministic Python / `LangGraph` `StateGraph` nodes enforce business rules (ISO dates, `1–90` day hold cap, `>= 25` minimum deposit, closure reasons).
   - Free-text requests targeting `extensions.risk_level == "high"` agents **must** be intercepted by `before_tool_callback` (`pending_approval` -> `TASK_STATE_INPUT_REQUIRED`) so the customer explicitly approves structured parameters before execution.

3. **Authenticated Identity & Internal Field Isolation**
   - `customer_id` is resolved exclusively by the Channel Gateway (`config/identity.yaml`) and injected server-side by the Command Agent — never trusted from LLM extraction or exposed in customer-facing UI forms.
   - Internal orchestration properties (`customer_id`, `confirmed`, or any JSON Schema property with `"x-internal": true`) must remain hidden from `SchemaForm` and `ApprovalFormCard`.

4. **Event-Loop Safety in Execution Agents**
   - `SimpleAgentExecutor.execute` runs inside an async Starlette server; synchronous `execute(payload)` handlers (such as `address_change.execute`, which calls USPS enrichment) must always be dispatched via `asyncio.to_thread(...)` so `asyncio.run(...)` or blocking I/O never stalls or crashes the event loop.

5. **Zero-Credential Test & Telemetry Defaults**
   - `OTEL_EXPORTER` defaults to `"none"` so unit/integration tests and local quickstarts run cleanly offline without noisy span dumps or cloud credentials (`"console"` and `"otlp"` opt-in via environment).
   - CI/CD runs exclusively via [`cloudbuild.yaml`](cloudbuild.yaml) (zero `.github/workflows/`).

6. **Public Showcase Air Gap & Fictional Fixtures (`ADR-005`)**
   - All sample customers, accounts, and addresses across code, `config/*.yaml`, tests, docs, and screenshots must remain 100% synthetic (e.g., `742 Evergreen Ter, Springfield, IL 62704`, `example.com`). Never commit `.env` files, API keys, real residential addresses, or enterprise customer identifiers.
