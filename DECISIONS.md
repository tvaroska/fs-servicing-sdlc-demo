# DECISIONS.md — Architecture Decision Records (`fs-servicing`)

## ADR-001: Registry-Driven Discovery & Uniform A2A v1.0 Transport
- **Status:** Accepted
- **Context:** Banking servicing spans dozens of workflows that evolve independently. Hardcoding downstream URLs, schemas, and custom REST payloads in the orchestrator and web UI couples every release across teams.
- **Decision:** Every execution agent self-registers an A2A Agent Card (`extensions.display_name`, `extensions.risk_level`, `extensions.input_schema`) with the Agent Registry (`:8000`) and sends 30-second heartbeats. Both `Channel Gateway -> Command Agent` and `Command Agent -> Execution Agents` communicate over **A2A Protocol v1.0** (`SendMessage` JSON-RPC + `A2A-Version: 1.0`, with `enable_v0_3_compat=True` for v0.3 clients). Both the Command Agent's LLM tools (`_make_agent_tool`) and the Next.js Service Forms (`SchemaForm`) are synthesized dynamically from those registered Agent Cards.
- **Consequences:** Deploying a new execution agent adds both conversational routing and structured web forms with zero changes to the Gateway, Command Agent, or UI.

## ADR-002: Polyglot Agent Frameworks Behind a Standard Envelope (`Google ADK` + `LangGraph`)
- **Status:** Accepted
- **Context:** Enterprise engineering teams rarely standardize on a single agent SDK across every line of business — conversational front doors benefit from native Gemini tool-calling sessions, while deterministic back-office operations fit explicit state machines.
- **Decision:** Use **Google ADK** (`LlmAgent` + `Runner` on `gemini-3.8-flash`) for the conversational Command Agent (`:8100`) and Address Change specialist (`:8201`), and **LangGraph** compiled `StateGraph` pipelines (`validate -> process`) for Mail Hold (`:8202`), Open New Account (`:8203`), and Close Account (`:8204`). Wrap all specialists with `agents/common/a2a_server.py` so callers interact only with A2A v1.0 tasks and artifacts.
- **Consequences:** Demonstrates genuine multi-framework interoperability over A2A without leaking framework-specific types across service boundaries.

## ADR-003: Protocol-Level Two-Phase Enrichment (`needs_confirmation` -> `TASK_STATE_INPUT_REQUIRED`)
- **Status:** Accepted
- **Context:** Customers frequently type misspelled or incomplete inputs (e.g., `"742 Evrgreen Ter, Springfeld"` without state or ZIP). Rejecting outright frustrates users, while silently mutating banking records risks writing the wrong address.
- **Decision:** Support a generic two-phase execution contract. On Phase 1, any specialist detecting incomplete/fuzzy data can call an external authority (such as the USPS Addresses v3 API) and return `{"status": "needs_confirmation", "original": ..., "suggested": ..., "changes": [...]}` mapped to A2A `TASK_STATE_INPUT_REQUIRED`. The Command Agent presents the diff to the customer and, upon confirmation, re-invokes the specialist with `confirmed=True` (Phase 2).
- **Consequences:** Cuts multi-turn field interrogation down to a single confirmation turn while guaranteeing validated data before persistence.

## ADR-004: Risk-Gated Chat Approval vs. Structured Form Bypass
- **Status:** Accepted
- **Context:** Extracting parameters from free-text chat carries non-zero ambiguity for high-consequence actions (opening or closing accounts), whereas a customer submitting an explicit structured form has already inspected every field.
- **Decision:** Each agent declares `extensions.risk_level` (`"low"` or `"high"`). When a free-text chat turn invokes a `"high"`-risk tool, `before_tool_callback` halts execution, stores `pending_approval` in session state, and emits an editable `approval_form` artifact (`TASK_STATE_INPUT_REQUIRED`). Structured form submissions (`input_mode="form"`) route directly via `send_a2a_direct()` without an extra LLM turn or duplicate confirmation card.
- **Consequences:** High-risk conversational actions always have human-in-the-loop sign-off on exact parameters, while structured self-service stays single-step and deterministic.

## ADR-005: Public Showcase Air Gap & Synthetic Fixtures
- **Status:** Accepted
- **Context:** As a reusable reference architecture, the repository must be safe to clone, test offline, and publish externally without leaking personal data, internal infrastructure paths, or cloud project IDs.
- **Decision:** Enforce synthetic-only fixtures (`742 Evergreen Ter, Springfield, IL 62704`, `CUST001..CUST003`, `example.com`), `.env.example` templates only, Cloud Build CI (`cloudbuild.yaml`), Tier-2 `GM3` Light semantic UI tokens ([`.stitch/DESIGN.md`](.stitch/DESIGN.md)), and automated leak/link verification in `tests/test_repo_hygiene.py`.
- **Consequences:** Every commit stays clean, portable, and ready for external sharing.
