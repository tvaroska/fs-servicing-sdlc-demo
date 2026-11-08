# Architecture

Deep-dive into the fs-servicing multi-agent banking platform architecture (commercial and consumer).

## 1. System Overview

### High-Level Architecture

```
  Slack ──>
  Email ──>  +------------------------+
  Web UI ──> | Channel Gateway        |
  SMS ────>  | (FastAPI, :8300)        |
             |                        |
             | - identity resolution  |
             | - response routing     |
             | - channel adapters     |
             +----------+-------------+
                        |                          +----------------+
                        | A2A v1.0                 | Agent Registry |
                        | (SendMessage)            | (FastAPI,:8000)|
                        v                          |                |
             +-----------------------+             | - registration |
             |   Command Agent       |             | - heartbeats   |
             |   (Google ADK, :8100) |             | - discovery    |
             |                       |             +----------------+
             |   LlmAgent + Runner   |                    ^
             |   gemini-3.8-flash    |                    |
             |   Session per task    |                    | self-register
             |   Dynamic A2A tools   |                    | + heartbeat
             +----+------------+-----+                    |
                  |            |                          |
     GET /agents  |            | JSON-RPC                 |
                  |            | (A2A v1.0)               |
                  v            v                          |
             +------------------+                         |
             | Execution Agents +-------------------------+
             | :8201-8204       |
             |                  |
             | - SendMessage    |
             | - /.well-known/  |
             |   agent-card.json|
             +------------------+
```

### Component Table

| Component | Framework | Port | Role |
|-----------|-----------|------|------|
| Agent Registry | FastAPI | 8000 | Central agent discovery and health tracking |
| Command Agent | Google ADK | 8100 | LLM orchestrator — classifies, extracts, clarifies, routes |
| Address Change Agent | Google ADK | 8201 | Execution agent (low risk) + USPS v3 enrichment |
| Mail Hold Agent | LangGraph (`StateGraph`) | 8202 | Execution agent (low risk) |
| Open New Account Agent | LangGraph (`StateGraph`) | 8203 | Execution agent (high risk) |
| Close Account Agent | LangGraph (`StateGraph`) | 8204 | Execution agent (high risk) |
| Channel Gateway | FastAPI | 8300 | Multichannel ingress — identity resolution, response routing |
| Request App | Next.js | 3000 | Customer-facing web UI |

### Communication Patterns

| Path | Protocol | Purpose |
|------|----------|---------|
| Channels -> Channel Gateway | Channel-native | Slack events, email, HTTP/JSON, SMS |
| Channel Gateway -> Command Agent | A2A v1.0 (JSON-RPC) | `SendMessage` (`A2A-Version: 1.0`) with resolved `customer_id` and text |
| Request App -> Agent Registry | HTTP REST | `GET /agents` to fetch agent cards for dynamic form generation |
| Command Agent -> Agent Registry | HTTP REST | `GET /agents` to discover available agents for tool generation |
| Command Agent -> Execution Agents | A2A v1.0 (JSON-RPC) | `SendMessage` (`A2A-Version: 1.0`) to execute tasks |
| Execution Agents -> Agent Registry | HTTP REST | `POST /agents/register` + `POST /agents/{name}/heartbeat` |

---

## 2. Component Details

### Agent Registry

The registry is a stateless FastAPI service that maintains an in-memory map of registered agents. It is the single source of truth for agent discovery — no static configuration files exist for agent URLs.

**API Endpoints:**

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/agents/register` | Agent self-registers by posting its full agent card |
| `POST` | `/agents/{name}/heartbeat` | Agent confirms it is alive |
| `GET` | `/agents` | List agents, optionally filtered by `?status=available` |
| `GET` | `/agents/{name}` | Get a single agent card |
| `DELETE` | `/agents/{name}` | Deregister an agent |
| `GET` | `/health` | Health check |

**Agent Card Schema (Registry):**

```python
class AgentCard(BaseModel):
    name: str                    # e.g. "address_change"
    url: str                     # e.g. "http://localhost:8201"
    version: str                 # e.g. "1.0.0"
    description: str             # Human-readable description
    capabilities: dict           # A2A capabilities (streaming, push)
    defaultInputModes: list[str] # e.g. ["text/plain", "application/json"]
    defaultOutputModes: list[str]
    skills: list[dict]           # A2A skill descriptors
    extensions: dict             # Custom fields: display_name, risk_level, input_schema
    status: AgentStatus          # "available" | "unavailable"
    last_heartbeat: datetime     # UTC timestamp
```

**Heartbeat Mechanism:**
- Agents send heartbeats every 30 seconds (`POST /agents/{name}/heartbeat`)
- The registry checks heartbeat freshness on every `GET /agents` call
- Agents with heartbeats older than 60 seconds are marked `unavailable`
- Unavailable agents are excluded from discovery results when filtered by status

**Source:** `agents/registry/server.py`, `agents/registry/models.py`

---

### Command Agent

The command agent is the LLM-powered orchestrator. It uses Google ADK's `LlmAgent` with Gemini to understand customer requests, and dynamically-generated tools to execute them via A2A.

**Orchestration Flow:**

```
Customer text
      |
      v
  LlmAgent (Gemini)
      |
      +-- understands request (classification)
      +-- extracts structured fields
      +-- asks clarifying questions if fields are missing
      +-- for high-risk: asks for confirmation before calling tool
      +-- calls the appropriate tool (A2A execution)
      +-- reports result to customer
```

**Dynamic Tool Generation:**

The command agent does not hardcode knowledge of specific workflows. Instead, on startup it:

1. Queries the registry for all available agents (`AgentDiscovery.refresh()`)
2. For each agent card, creates a callable Python function via `_make_agent_tool()`
3. Each tool function has a typed signature built from the agent's `input_schema` using `inspect.Parameter`
4. High-risk tools include a docstring warning that instructs the LLM to confirm with the user before calling
5. These tools are passed to the `LlmAgent` constructor

```python
# Simplified from agents/command/agent.py

def _make_agent_tool(name, description, risk_level, agent_url, properties, required):
    # Build inspect.Parameter list from JSON Schema properties
    for pname, pprops in properties.items():
        ptype = float if pprops.get("type") == "number" else str
        params.append(inspect.Parameter(pname, ..., annotation=ptype))

    def tool_fn(**kwargs) -> dict:
        # customer_id is injected from the authenticated session, not from LLM extraction
        kwargs["customer_id"] = get_customer_id_from_session()
        return _send_a2a(agent_url, kwargs)

    tool_fn.__signature__ = inspect.Signature(params)
    return tool_fn
```

**Dynamic System Prompt:**

The instruction function is a callable that receives the ADK context and builds the system prompt at runtime. It includes:
- The current `customer_id` from session state
- A list of high-risk tools (for the confirmation rule)
- General workflow rules (extract fields, ask for missing info, call tool, report result)

**ADK Session State:**

The command agent maintains a **persistent session per customer** (not per request, not per channel). On each message:

```python
session = await session_service.get_session(
    app_name="command_agent",
    user_id=customer_id,
    session_id=customer_id,  # keyed by customer
)
if not session:
    session = await session_service.create_session(...)
```

This enables cross-channel conversation continuity — if a customer starts an address change on web and sends a follow-up on Slack, the LLM sees the full conversation history and treats it as a continuation. The command agent receives `customer_id` and `text` only; it has no awareness of which channel the message came from.

**Registry Refresh Loop:**

The `AgentDiscovery` class polls the registry every 30 seconds in a background task. If an agent goes down and comes back, the command agent picks it up automatically.

**Source:** `agents/command/agent.py`, `agents/command/server.py`, `agents/command/discovery.py`

---

### Execution Agents

All execution agents follow the same pattern, implemented via the shared `build_a2a_app()` helper in `agents/common/a2a_server.py`.

**A2A Server Pattern:**

```python
app = build_a2a_app(
    agent_card=_sdk_card,        # a2a-sdk 1.1+ AgentCard advertising A2A v1.0 JSON-RPC
    execute_fn=execute,          # sync or async callable: dict -> dict
    agent_name="address_change",
    port=8201,
    registry_card=AGENT_CARD,    # Registry card carrying extensions (risk_level, input_schema)
)
```

`build_a2a_app()` provides:
- **A2A v1.0 protocol compliance** — `/.well-known/agent-card.json` and `SendMessage` JSON-RPC (`enable_v0_3_compat=True` also serves legacy `/.well-known/agent.json` and `message/send`)
- **Health endpoint** — `GET /health`
- **Self-registration** — `POST /agents/register` to registry on startup
- **Heartbeat loop** — `POST /agents/{name}/heartbeat` every 30 seconds
- **Graceful shutdown** — cancels heartbeat task and closes HTTP client

**SimpleAgentExecutor:**

Wraps a sync or async `execute(data: dict) -> dict` function into the A2A `AgentExecutor` interface:
1. Extracts the payload from the incoming A2A `DataPart` message
2. Dispatches synchronous `execute` functions via `asyncio.to_thread(...)` so blocking or nested `asyncio.run(...)` calls never stall the event loop
3. Emits a `result` artifact via `TaskUpdater.add_artifact(...)`
4. Emits terminal/continuation task status (`complete()`, `requires_input()`, or `failed()`)

**Agent Card with Extensions:**

Each agent declares its metadata in an A2A-compliant agent card, with custom fields in the `extensions` dict:

```json
{
  "name": "address_change",
  "url": "http://localhost:8201",
  "version": "1.0.0",
  "description": "Updates a customer's mailing or primary address on file",
  "capabilities": { "streaming": false, "pushNotifications": false },
  "skills": [{ "id": "address_change", "name": "Address Change", ... }],
  "extensions": {
    "display_name": "Address Change",
    "risk_level": "low",
    "input_schema": {
      "type": "object",
      "required": ["street", "city", "state", "zip_code", "effective_date"],
      "properties": { ... }
    }
  }
}
```

Each agent owns a single `agent_card` that serves all consumers:
- **Registry** — receives the full card on registration; stores and serves it via `GET /agents`
- **Command Agent** — reads agent cards from the registry at startup to generate LLM tools (uses `description`, `input_schema`) and apply approval gating (uses `risk_level`)
- **Request App** — reads agent cards from the registry at startup to generate the service picker and dynamic forms (uses `display_name`, `input_schema`, `risk_level`)

The `extensions` field carries platform-specific metadata (`risk_level`, `input_schema`, `display_name`) while keeping the card A2A-compliant.

**Simulated Execution:**

Agents validate inputs and return mock responses. No real banking backends are involved. Each agent's `execute()` function checks required fields, applies basic business rules (e.g., date validation, minimum deposit), and returns a success/failure dict.

**Source:** `agents/common/a2a_server.py`, `agents/*/server.py`, `agents/*/agent.py`

---

### Channel Gateway

The channel gateway decouples channel-specific connectivity (web UI, Slack, email, SMS) from the command agent. It knows about channels but nothing about banking. The command agent knows about banking but nothing about channels.

**Internal Components:**

```
+---------------------------------------------+
|  Channel Adapters                            |
|  (Web, Slack, Email, SMS, ...)               |
+----------------------+-----------------------+
                       |
                       v
+---------------------------------------------+
|  Identity Resolver                           |
|  (channel, channel_user_id) -> customer_id   |
+----------------------+-----------------------+
                       |
                       v
+---------------------------------------------+
|  A2A Client                                  |
|  - sends messages to command agent           |
|  - receives responses                        |
+----------------------+-----------------------+
                       |
                       v
+---------------------------------------------+
|  Response Router                             |
|  - task_id -> (channel, reply_address)       |
|  - delivers response to originating channel  |
+---------------------------------------------+
```

**API Endpoints:**

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/message` | Receive a message from any channel |
| `GET` | `/health` | Health check |

**Normalized Message Envelope:**

All channel adapters produce the same internal format:

```python
class InboundMessage(BaseModel):
    customer_id: str          # populated by identity resolver
    text: str                 # free-text content
    channel: str              # "web" | "slack" | "email" | "sms"
    channel_user_id: str      # original user ID in the channel
    channel_message_id: str   # for response routing / deduplication
    metadata: dict = {}       # channel-specific extras
```

**Identity Resolution:**

Maps `(channel, channel_user_id)` to canonical `customer_id` using a static YAML config at `config/identity.yaml`. Each customer can be reached on multiple channels:

```yaml
- customer_id: "CUST001"
  channels:
    web: "session_jsmith"
    slack: "U04JSMITH"
    email: "john.smith@example.com"
```

Unknown users are rejected with HTTP 403.

**Response Routing:**

The `ResponseRouter` tracks two things:
- `task_id -> RouteEntry` — which channel/user originated each task
- `customer_id -> task_id` — the active task per customer (for follow-up correlation)

When a follow-up message arrives from the same customer (possibly on a different channel), the router reuses the existing task and updates the reply channel to the most recent one. This enables cross-channel conversation continuity without the command agent needing any channel awareness.

**Channel Adapters:**

Each adapter implements the `ChannelAdapter` interface (`parse_message(raw) -> InboundMessage`). Currently implemented:
- **WebAdapter** — HTTP/JSON from the web UI

Future adapters (Slack Events API, IMAP poller, SMS webhook) follow the same interface.

**Source:** `agents/gateway/server.py`, `agents/gateway/identity.py`, `agents/gateway/response_router.py`, `agents/gateway/a2a_client.py`, `agents/gateway/adapters/`

---

### Request App

The request app is a Next.js application with the following pages:

| Page | Description |
|------|-------------|
| Login | Mock authentication against `config/customers.yaml` |
| New Request | Two input modes: free-text OR service-specific form (generated from agent registry) |
| Approval | Dynamic form rendered from agent's `input_schema` for high-risk free-text requests |
| Dashboard | List of all sessions with status, extracted data, results, and conversation history |
| Logs | Filterable view of structured JSON logs from all services |

**Two Input Modes:**

1. **Free-text** — customer types a natural language request. The command agent classifies, extracts fields, and may ask clarifying questions. For high-risk workflows, an approval form is shown before execution.
2. **Service form** — the app reads the agent registry (`GET /agents`) and presents a service picker. Selecting a service renders a dynamic form from the agent's `input_schema`. Submitted directly for routing — no approval step needed.

Forms from the agent registry serve three roles:
- **Input forms** — for new service form submissions
- **Display forms** — for viewing submitted request details (read-only)
- **Approval forms** — for reviewing high-risk free-text requests (editable, with approve/cancel)

**State Management:**

- **Client-side:** React state (via hooks/context) holds the current customer, active session ID, and conversation history
- **Server-side:** Two layers of state:
  - **ADK `InMemorySession`** — ephemeral working memory during a conversation. Holds LLM context, in-progress field extraction, and approval state. Lost on server restart.
  - **SQLite `ServiceRequest`** — durable record of the request lifecycle. The Command Agent creates it on first contact and syncs key state (status, extracted_data, result) at each transition. Powers the dashboard and survives restarts.

The Command Agent is the sole owner of `ServiceRequest` records — the Request App reads them via API but never writes directly.

**Agent Interaction:**

The app communicates with the command agent via HTTP:
- Messages reach the command agent via the **Channel Gateway** (`POST /message` on the gateway, which forwards via A2A `message/send`)
- Two input modes are supported:
  - **Free-text mode** (default): `{customer_id, text}` — LLM classifies, extracts, and routes
  - **Form mode**: `{customer_id, input_mode: "form", workflow_type, form_data: {...}}` — skips LLM classification/extraction, routes directly to the named execution agent
- `GET /agents` (registry) — fetch available agents and their input schemas for dynamic form generation

**Source:** `ui/`

---

## 3. Key Patterns

### Plugin Architecture

Adding a new workflow requires zero changes to the command agent:

1. Deploy a new agent process with an `execute()` function and agent card
2. The agent self-registers with the registry on startup
3. The command agent's discovery loop picks it up within 30 seconds
4. The LLM automatically includes the new agent in its classification based on the agent's description
5. If the agent declares `risk_level: "high"`, the approval gate activates automatically

This works because the command agent's tools and system prompt are both generated dynamically from registry data.

### Dynamic Tool Generation

The `_make_agent_tool()` function in `agents/command/agent.py` bridges the gap between A2A agent cards and ADK tool functions:

1. Reads `input_schema.properties` from the agent card
2. Creates `inspect.Parameter` objects with correct types and defaults
3. Attaches a typed `__signature__` to the tool function
4. ADK serializes this signature to the LLM's function-calling schema
5. When the LLM calls the tool, the function sends the payload to the agent via A2A JSON-RPC

This means the LLM sees properly typed tool definitions without any manual schema maintenance.

### Risk-Based Approval Gating

The approval gate is declared per-agent, not hardcoded in the orchestrator. It only activates for **free-text** submissions:

1. Each agent sets `risk_level` in its agent card's `extensions`
2. The command agent reads `risk_level` from the registry
3. High-risk tools get a docstring warning: _"You MUST present the details to the customer and get explicit confirmation BEFORE calling this tool"_
4. The LLM follows this instruction and asks for confirmation
5. The UI renders the approval form from the agent's `input_schema`
6. **Form submissions bypass approval** — the customer already provided explicit structured input

Adding a new risk level (e.g., `medium` requiring manager approval) is a matter of updating the system prompt logic — no individual agents need to change.

### Session-Per-Customer Conversation Context

The command agent maintains a **persistent session per customer**, keyed by `customer_id`. All messages from a customer — regardless of which channel they arrive from — accumulate in the same session. This enables:

- **Multi-turn clarification** — if the LLM asks "What is your new ZIP code?" and the customer replies on a different channel, the LLM sees the full conversation and can extract the missing field
- **Cross-channel correlation** — if a customer has an in-flight address change and sends "actually make it 456 Oak Ave" from Slack, the LLM sees the prior web context and treats it as an amendment
- **Conflict detection** — if a customer sends contradictory requests from different channels, the LLM sees both in conversation history and asks for clarification

The channel gateway handles the routing mechanics (identity resolution, response routing). The command agent just sees a stream of messages per customer.

### Multichannel Architecture

The channel gateway implements a clean separation of concerns:

| Layer | Knows about channels | Knows about banking |
|-------|---------------------|---------------------|
| Channel Gateway | Yes | No |
| Command Agent | No | Yes |

The gateway is intentionally thin — a stateless proxy with identity resolution and response routing. All semantic understanding (is this a follow-up? a new request? a contradiction?) is handled by the command agent's LLM with full conversation history.

Adding a new channel requires only a new adapter in `agents/gateway/adapters/` and identity mappings in `config/identity.yaml`. No changes to the command agent or execution agents.

### Heartbeat-Based Availability

```
Agent starts -> POST /agents/register -> status: available
Every 30s   -> POST /agents/{name}/heartbeat -> last_heartbeat updated
Agent dies   -> no heartbeat for 60s -> status: unavailable
Agent restarts -> POST /agents/register -> status: available again
```

The registry lazily checks heartbeat freshness on `GET /agents` — no background timer needed in the registry itself.

---

## 4. Request Lifecycle

### Low-Risk Request (e.g., Address Change)

```
Customer: "Please change my address to 123 Oak St, Springfield, IL 62701"
   |  (via web, Slack, email, etc.)
   v
Channel Gateway:
   - Adapter parses channel-native message
   - Identity resolver: (web, session_jsmith) -> CUST001
   - A2A message/send {customer_id: "CUST001", text: "..."}
   |
   v
Command Agent (LlmAgent):
   1. LLM classifies request -> address_change
   2. LLM extracts fields -> {street, city, state, zip_code}
   3. LLM checks: all required fields present? YES
   4. LLM calls address_change tool
   |
   v
_send_a2a() -> POST http://localhost:8201 (JSON-RPC message/send)
   |
   v
Address Change Agent:
   - Validates input
   - Returns {status: "completed", confirmation_number: "AC-12345", ...}
   |
   v
Command Agent: LLM formats result for customer
   |
   v
Channel Gateway: routes response to originating channel
   |
   v
Channel: displays "Your address has been updated"
```

### Low-Risk with Clarification

```
Customer: "I want to hold my mail"
   |
   v
Command Agent (LlmAgent):
   1. LLM classifies -> mail_hold
   2. LLM extracts fields -> {customer_id} only
   3. Missing: start_date, end_date, address
   4. LLM responds: "I'd be happy to help! When would you like the hold to start and end?"
   |
   v
Request App: displays question, shows reply form
   |
   v
Customer: "From March 1 to March 15 for my primary address"
   |
   v
Command Agent (same session):
   1. LLM sees full conversation context
   2. Extracts: {start_date: "2026-03-01", end_date: "2026-03-15", address: "primary"}
   3. All fields present -> calls mail_hold tool
   ...
```

### High-Risk Request (e.g., Open New Account)

```
Customer: "I want to open a savings account with $500"
   |
   v
Command Agent (LlmAgent):
   1. LLM classifies -> new_account (risk_level: high)
   2. LLM extracts: {account_type: "savings", initial_deposit: 500}
   3. Tool docstring says: MUST confirm before calling
   4. LLM responds with details and asks for confirmation
   |
   v
Request App:
   - Detects approval_required in session state
   - Renders approval form from input_schema
   - Fields pre-filled: account_type=savings, initial_deposit=500, currency=USD
   - Customer can edit any field
   |
   v
Customer: clicks "Approve" (or edits fields first)
   |
   v
Request App: sends "I approve" + approved_data as state_delta
   |
   v
Command Agent:
   - LLM sees approval
   - Calls new_account tool with confirmed data
   |
   v
New Account Agent:
   - Validates (min $25 deposit, valid account type)
   - Returns {status: "completed", account_number: "ACC-98765", ...}
```

### Cross-Channel Request (Start on Web, Continue on Slack)

```
Customer on Web: "Change my address to 123 Main St"
   |
   v
Channel Gateway:
   - WebAdapter parses message
   - Identity: (web, session_jsmith) -> CUST001
   - Creates task t1, registers route: t1 -> (web, session_jsmith)
   - Forwards to command agent
   |
   v
Command Agent (session CUST001):
   - Classifies -> address_change
   - Missing fields (city, state, zip)
   - Responds: "What city and state?"
   |
   v
Gateway routes response to web (originating channel)

--- later, customer switches to Slack ---

Customer on Slack: "Springfield, IL 62701"
   |
   v
Channel Gateway:
   - Identity: (slack, U04JSMITH) -> CUST001
   - Active task for CUST001? Yes -> t1
   - Updates route: t1 -> (slack, U04JSMITH)  (most recent channel)
   - Forwards to command agent
   |
   v
Command Agent (same session CUST001):
   - Sees full conversation: address change + "Springfield, IL 62701"
   - Extracts remaining fields, calls address_change tool
   |
   v
Gateway routes response to Slack (most recent channel)
```

### State Transitions

```
submitted ──> in_progress ──> completed
                  |
                  +──> awaiting_info ──> in_progress ──> ...
                  |
                  +──> awaiting_approval ──> in_progress ──> completed
                  |                    |
                  |                    +──> cancelled
                  |
                  +──> failed
```

---

## 5. Data Model

### Customer (pre-seeded from `config/customers.yaml`)

```python
class Customer(BaseModel):
    customer_id: str
    username: str
    password: str
    full_name: str
    email: str
    phone: str
    addresses: list[Address]    # [{street, city, state, zip, type}]
    accounts: list[Account]     # [{account_id, type, balance}]
```

### ServiceRequest

```python
class ServiceRequest(BaseModel):
    request_id: str             # UUID
    trace_id: str | None        # OTel trace ID for Cloud Trace correlation
    customer_id: str
    created_at: datetime
    updated_at: datetime
    status: RequestStatus       # submitted|in_progress|awaiting_info|
                                # awaiting_approval|completed|failed|cancelled
    original_text: str          # Customer's free-text input
    workflow_type: str | None   # Free-form string from agent name (e.g. "address_change", "mail_hold")
    extracted_data: dict        # Structured fields extracted by LLM
    result: dict | None         # Execution agent response
    conversation: list[ConversationMessage]  # [{role, message, timestamp}]
```

### ConversationMessage

```python
class ConversationMessage(BaseModel):
    role: Literal["customer", "agent"]
    message: str
    timestamp: datetime
```

### Storage Layer

SQLite via Python's `sqlite3` stdlib. The `Storage` class in `agents/common/storage.py` provides:

| Method | Description |
|--------|-------------|
| `create_request(customer_id, text)` | Create a new ServiceRequest |
| `get_request(request_id)` | Fetch by ID |
| `list_requests(customer_id)` | List all requests for a customer |
| `update_status(request_id, status)` | Update request status |
| `update_extracted_data(request_id, data)` | Set extracted fields |
| `merge_extracted_data(request_id, data)` | Merge new fields into existing |
| `update_result(request_id, result)` | Set execution result |
| `add_message(request_id, role, message)` | Append to conversation history |

JSON fields (`extracted_data`, `result`, `conversation`) are serialized as TEXT columns. The database defaults to in-memory (`:memory:`) for testing but can be pointed at a file path for persistence.

---

## 6. Observability

Distributed tracing, metrics, and structured logging are implemented using the **OpenTelemetry SDK** with vendor-neutral **OTLP HTTP** exporters (`OTLPSpanExporter` / `OTLPMetricExporter`) compatible with any OpenTelemetry Collector, Jaeger, or Google Cloud Trace / Cloud Monitoring OTLP ingestion.

### Stack

| Layer | SDK | Exporter Modes (`OTEL_EXPORTER`) |
|-------|-----|----------------------------------|
| Tracing | `opentelemetry-sdk` | `none` (default), `console`, `otlp` |
| Metrics | `opentelemetry-sdk` | `none` (default), `console`, `otlp` |
| Logging | Custom `JSONFileHandler` | Structured JSON (`logs/app.jsonl`) with W3C `trace_id` / `span_id` |

Set `OTEL_EXPORTER=console` for local terminal inspection or `OTEL_EXPORTER=otlp` with `OTEL_EXPORTER_OTLP_ENDPOINT` for collector export.

### Tracing Setup

Two initialization paths in `agents/common/tracing.py`:

| Function | Used by | What it instruments |
|----------|---------|---------------------|
| `setup_tracing_adk(name)` | Command Agent, Address Change | ADK native telemetry (LLM calls, tool calls, agent invocations) + httpx |
| `setup_tracing(name)` | Registry, Mail Hold, New Account, Close Account | FastAPI/Starlette (inbound HTTP) + httpx (outbound A2A/registry) |

Every service calls its setup function before app creation. Context propagation between services uses the W3C `traceparent` header, injected automatically by the httpx instrumentation.

### Trace Waterfall

A single request produces a correlated trace across all services:

```
[A2A message/send — command_agent]                    ──── 1200ms
  ├─[GET /agents — agent_registry]                   ────   45ms
  ├─[a2a_call — classify + extract (LLM)]            ────  380ms
  └─[POST /a2a — address_change]                     ────  650ms
      └─[execute — address_change_agent]             ────  600ms
```

### Business Spans and Attributes

Manual spans and attributes in `agents/command/agent.py` and `agents/command/server.py`:

| Span / Attribute | Location | Purpose |
|------------------|----------|---------|
| `a2a_call` span | `agent.py` | Wraps outbound A2A execution calls |
| `approval_required` event | `agent.py` | Marks high-risk approval gate |
| `app.customer_id` | `server.py` | Links trace to customer |
| `app.workflow_type` | `server.py` | Links trace to workflow |
| `app.input_mode` | `server.py` | Free-text vs form submission |

### Metrics

Defined in `agents/common/metrics.py`, exported to Cloud Monitoring every 60 seconds:

| Metric | Type | Description |
|--------|------|-------------|
| `app.requests` | Counter | Total service requests |
| `app.request.duration` | Histogram (ms) | Request processing duration |
| `app.a2a_call.duration` | Histogram (ms) | A2A inter-agent call duration |
| `app.errors` | Counter | Total errors |

### Log Correlation

The `JSONFileHandler` in `agents/common/logging.py` injects OTel trace context into every log entry:

- `trace_id` — 32-char hex, matches Cloud Trace
- `span_id` — 16-char hex
- `logging.googleapis.com/trace` — GCP resource path for automatic trace ↔ log linking

### Trace-to-Request Correlation

`ServiceRequest.trace_id` stores the OTel trace ID at request creation time. This enables two-way lookup:

| Starting from | You can |
|---------------|---------|
| Request in DB | Look up `trace_id` → open in Cloud Trace console |
| Trace in GCP | Read `app.customer_id` from span → query DB |
| Customer complaint | Find request by `customer_id` → get `trace_id` → see full trace |

**Source:** `agents/common/tracing.py`, `agents/common/metrics.py`, `agents/common/logging.py`
