# Project Specification: Banking Service Request Platform

## 1. Overview

A multi-agent system for banking service requests covering both commercial and consumer banking (e.g., address change for a car loan). Customers submit requests via a web UI — either as free-text or through service-specific forms dynamically generated from the agent registry. A command agent (orchestrator) classifies the request, gathers missing information through conversation, and routes to specialized execution agents via the Google A2A protocol.

**Domain:** Banking (commercial and consumer)
**Goal:** Reference architecture showcase
**LLM:** Gemini platform (`gemini-3.8-flash`)

---

## 2. Architecture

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
             |   - Classifies        |                    ^
             |   - Converses         |                    |
             |   - Routes            |                    | self-register
             +----+------------+-----+                    | + heartbeat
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

### Components (separate processes, microservice-style)

| Component | Framework | Port | Description |
|-----------|-----------|------|-------------|
| Channel Gateway | FastAPI | 8300 | Multichannel ingress — identity resolution, response routing |
| Command Agent | Google ADK | 8100 | Orchestrator (`gemini-3.8-flash`) |
| **Agent Registry** | FastAPI | 8000 | Central registry for agent discovery |
| Address Change Agent | Google ADK | 8201 | Execution agent, risk: `low` |
| Mail Hold Agent | LangGraph (`StateGraph`) | 8202 | Execution agent, risk: `low` |
| Open New Account Agent | LangGraph (`StateGraph`) | 8203 | Execution agent, risk: `high` |
| Close Account Agent | LangGraph (`StateGraph`) | 8204 | Execution agent, risk: `high` |
| Request App | Next.js | 3000 | Customer-facing web UI |

### Communication

- **Channels -> Channel Gateway:** Channel-native (HTTP/JSON, Slack events, email, SMS)
- **Channel Gateway -> Command Agent:** Google A2A v1.0 protocol (`SendMessage` JSON-RPC)
- **Command Agent <-> Agent Registry:** HTTP (query available agents, get agent cards)
- **Command Agent <-> Execution Agents:** Google A2A v1.0 protocol (`SendMessage`, task lifecycle, JSON artifacts)
- **Execution Agents -> Agent Registry:** Self-register on startup, periodic heartbeats
- **Request App -> Agent Registry:** HTTP (`GET /agents` for dynamic form generation)
- Plugin-style: new workflows are added by deploying a new agent process — it self-registers with the registry, and the command agent discovers it automatically

---

## 3. Request App (Next.js UI)

### 3.1 Authentication
- Mock login page with pre-seeded customer accounts (username/password)
- Pre-seeded customers stored in a YAML config file (`config/customers.yaml`)
- On login, customer ID and profile info are stored in client-side state (React context)

### 3.2 Two Input Modes

#### 3.2.1 Free-Text Input
- Single **free-text** input field where the customer describes their need in natural language
- Examples: "I moved to 123 Oak St, please update my address", "I need to hold my mail for 2 weeks", "Change the address on my car loan"
- Submit button sends the text + customer context to the Command Agent
- The Command Agent classifies the request, extracts fields, and may ask clarifying questions

#### 3.2.2 Service-Specific Forms
- The Request App reads the agent registry and renders a **service picker** listing all available services
- When the customer selects a service, the app dynamically generates a **structured form** from that agent's `input_schema` (field types, enums, defaults, validation rules)
- The customer fills in the form and submits — the data is sent through the Channel Gateway with `input_mode: "form"` and `workflow_type` included in the payload. The Command Agent detects the form mode, skips LLM classification/extraction, and routes directly to the execution agent
- **No approval step** is needed for form submissions, even for high-risk workflows, because the customer is already providing explicit structured input
- Forms serve three purposes: **input** (new requests), **display** (viewing submitted request details), and **approval** (reviewing high-risk free-text requests)

### 3.3 Approval Form (High-Risk Free-Text Requests Only)
- Approval is triggered only when a **free-text** request maps to a high-risk workflow
- The command agent extracts fields from the text and sends a pre-filled structured form (generated from the agent's `input_schema`) to the UI for review
- The form displays all extracted fields in editable inputs (e.g., account type dropdown, initial deposit input, currency selector)
- The customer can review, edit any field, and either **Approve** or **Cancel**
- On approval, the (potentially edited) data is sent back to the command agent, which then routes to the execution agent
- On cancel, the request is marked as `cancelled`
- The agent card declares `"risk_level": "high"` to trigger this flow — the command agent does not hardcode which workflows require approval
- When the same high-risk service is submitted via the service form directly, no approval is needed

### 3.4 Conversation Panel
- After submission, a chat-style panel displays messages between the customer and the Command Agent
- The Command Agent may ask clarifying questions (hybrid mode)
- Customer can reply to clarifications within the same request context

### 3.5 Request Status Dashboard
- Customer-facing view of all their submitted requests
- Status states: `submitted` | `in_progress` | `awaiting_info` | `awaiting_approval` | `completed` | `failed` | `cancelled`
- Each request shows: timestamp, original text, current status, conversation history

---

## 4. Channel Gateway

The channel gateway decouples channel-specific connectivity (web UI, Slack, email, SMS) from the command agent. It knows about channels but nothing about banking. The command agent knows about banking but nothing about channels.

### 4.1 Responsibilities
- **Identity resolution:** Maps `(channel, channel_user_id)` to canonical `customer_id` using `config/identity.yaml`
- **Message forwarding:** Sends normalized messages to the command agent via A2A `message/send`
- **Response routing:** Routes command agent responses back to the originating channel
- **Session tracking:** Maintains active task per customer for follow-up correlation

### 4.2 API Endpoints
| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/message` | Receive a message from any channel |
| `GET` | `/health` | Health check |

### 4.3 Channel Adapters
Each adapter implements the `ChannelAdapter` interface. Currently implemented: **WebAdapter** (HTTP/JSON). Future: Slack, email, SMS.

### 4.4 Cross-Channel Continuity
The gateway tracks `customer_id → task_id` so follow-up messages (even from a different channel) attach to the same A2A task. The command agent maintains a persistent session per customer, enabling cross-channel conversation continuity.

---

## 5. Command Agent (Orchestrator)

**Framework:** Google ADK
**LLM:** Gemini platform (`gemini-3.8-flash`)

### Input Modes via A2A

The Command Agent receives messages from the Channel Gateway via A2A v1.0 `SendMessage`. The payload is a `DataPart` containing:

- **Free-text mode** (default): `{customer_id, text}`. The LLM classifies the request, extracts fields, may ask clarifying questions, and routes to the execution agent.
- **Form mode**: `{customer_id, input_mode: "form", workflow_type, form_data: {...}}`. The command agent skips LLM classification and extraction, and routes directly to the named execution agent via `send_a2a_direct()`.

### Responsibilities
1. **Classification** (free-text only): Parse the request and determine which workflow it maps to
2. **Information extraction** (free-text only): Extract structured fields from the text (e.g., new address, dates)
3. **Clarification:** If required fields are missing or ambiguous, send a message back to the customer via the Request App asking for clarification
4. **Approval gate** (high-risk free-text only): For workflows with `extensions.risk_level: "high"` in the agent card (e.g., Open New Account), when the request came via free-text, the command agent does NOT route immediately. Instead, it constructs a pre-filled structured form with the extracted data and sends it to the UI for explicit customer review and approval. Only after the customer confirms the form does routing proceed. Form submissions bypass this gate since the customer already provided structured input explicitly.
5. **Routing:** Once all required information is gathered (and approved, if applicable), construct the structured JSON payload and send it to the appropriate execution agent via A2A
6. **State management:** Create and update `ServiceRequest` records in SQLite. The Command Agent is the sole owner of request lifecycle — it creates the record on first contact, updates status at each transition, and stores execution results. The Request App reads this data via API.

### Conversation Context
- Maintains context **per-request** (from submission to completion)
- Context includes: original request text, extracted fields so far, clarification Q&A history

---

## 6. Agent Registry

A dedicated service that acts as the central source of truth for all available execution agents. The command agent queries the registry — it never hardcodes agent URLs or capabilities.

### 6.1 Registration (agent -> registry)
- Each execution agent **self-registers** on startup by POSTing its agent card to the registry
- Agent card includes: name, description, A2A endpoint URL, input schema (JSON Schema), `risk_level`, capabilities, version
- Agents send periodic **heartbeats** to confirm they are alive
- If an agent stops sending heartbeats, the registry marks it as `unavailable`

### 6.2 Discovery (command agent + request app -> registry)
- Command agent queries the registry to get all available agents and their metadata for dynamic tool generation
- Request App queries the registry to get agent cards for dynamic form generation (service picker, input forms, approval forms)
- The registry returns agent cards filtered by status (`available` only)
- The command agent uses agent descriptions + input schemas to classify requests and build its system prompt dynamically
- No config file needed for agent URLs — the registry is the single source

### 6.3 Agent Card Schema

Agent cards follow the A2A protocol structure. Platform-specific fields (`display_name`, `risk_level`, `input_schema`) are placed in the `extensions` dict to keep the card A2A-compliant while carrying custom metadata.

```json
{
  "name": "open_new_account",
  "url": "http://localhost:8203",
  "description": "Opens a new checking or savings account for an existing customer",
  "version": "1.0.0",
  "capabilities": { "streaming": false, "pushNotifications": false },
  "defaultInputModes": ["text/plain", "application/json"],
  "defaultOutputModes": ["text/plain", "application/json"],
  "skills": [{ "id": "open_new_account", "name": "Open New Account" }],
  "extensions": {
    "display_name": "Open New Account",
    "risk_level": "high",
    "input_schema": {
      "type": "object",
      "properties": {
        "account_type": { "type": "string", "enum": ["checking", "savings"] },
        "initial_deposit": { "type": "number", "minimum": 25 },
        "currency": { "type": "string", "default": "USD" }
      },
      "required": ["account_type", "initial_deposit"]
    }
  },
  "status": "available",
  "last_heartbeat": "2026-03-17T10:00:00Z"
}
```

### 6.4 Risk Levels
| Level | Behavior |
|-------|----------|
| `low` | Command agent routes directly after extraction + clarification |
| `high` | For free-text requests: command agent sends pre-filled approval form before routing. For form submissions: routes directly (customer already provided structured input) |

Each agent declares its own risk level. The command agent reads it from the registry and acts accordingly. New risk levels (e.g., `medium` with manager approval) can be added later without changing individual agents.

### 6.5 Registry API Endpoints
| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/agents/register` | Agent self-registers (sends agent card) |
| `POST` | `/agents/{name}/heartbeat` | Agent sends heartbeat |
| `GET` | `/agents` | List all available agents (used by command agent and request app) |
| `GET` | `/agents/{name}` | Get single agent card |
| `DELETE` | `/agents/{name}` | Deregister an agent |
| `GET` | `/health` | Health check |

---

## 7. Execution Agents

All execution agents are **simulated** — they validate inputs, apply mock business logic, and return success/failure responses. No real backend systems.

Each agent self-registers with the Agent Registry on startup, declaring its capabilities, input schema, and risk level.

> **Note:** `customer_id` is not part of agent input schemas. It is injected automatically by the Command Agent from the authenticated user's login session before sending the A2A payload to the execution agent.

### 7.1 Address Change Agent (Google ADK)

**Risk level:** `low`

**Input schema:**
```json
{
  "street": "string",
  "city": "string",
  "state": "string",
  "zip_code": "string",
  "effective_date": "string (ISO date)"
}
```

**Simulated behavior:**
- Validate address format
- Return confirmation with updated address and effective date
- Simulated delay (1-2 seconds)

### 7.2 Mail Hold Agent (LangGraph)

**Risk level:** `low`

**Input schema:**
```json
{
  "start_date": "string (ISO date)",
  "end_date": "string (ISO date)",
  "address": "string (which address to hold mail for)"
}
```

**Simulated behavior:**
- Compiled `StateGraph` (`validate -> process`) checks date range (`end > start`, max 90 days)
- Returns confirmation with hold period details

### 7.3 Open New Account Agent (LangGraph)

**Risk level:** `high` (declared in agent card's `extensions.risk_level` — triggers approval form before execution)

**Input schema:**
```json
{
  "account_type": "checking | savings",
  "initial_deposit": "number",
  "currency": "string (default: USD)"
}
```

**Approval flow (free-text only):**
1. Customer writes free-text (e.g., "I want to open a savings account with $500")
2. Command agent extracts fields and builds pre-filled form
3. UI renders the form for customer review (account type, deposit, currency — all editable)
4. Customer approves or cancels
5. On approval, command agent routes the confirmed data to this agent

**Simulated behavior:**
- Compiled `StateGraph` (`validate -> open_account`) validates account type and deposit amount (min USD 25)
- Generates mock account number
- Returns confirmation with new account details

### 7.4 Close Account Agent (LangGraph)

**Risk level:** `high` (declared in agent card — triggers approval form before execution)

**Input schema:**
```json
{
  "account_id": "string",
  "reason": "string"
}
```

**Simulated behavior:**
- Validate account exists
- Return confirmation with closure details

---

## 8. Data Model

### State Ownership

The **Command Agent** is the single owner of `ServiceRequest` lifecycle. It creates records, updates status, stores extracted data and execution results in SQLite. The Request App reads request data via the Command Agent's API — it never writes to the database directly.

The ADK `InMemorySession` is ephemeral working memory used during a conversation (holds LLM context, in-progress extraction). The SQLite `ServiceRequest` is the durable record that survives restarts and powers the dashboard. The Command Agent syncs key state (status, extracted_data, result) from the session to the ServiceRequest at each transition.

### Customer (pre-seeded)
```
customer_id, username, password, full_name, email, phone,
addresses: [{ street, city, state, zip, type: "primary"|"mailing" }],
accounts: [{ account_id, type, balance }]
```

### Service Request
```
request_id, customer_id, created_at, updated_at,
status: submitted|in_progress|awaiting_info|awaiting_approval|completed|failed|cancelled,
original_text, workflow_type: string|null,
extracted_data: {}, result: {},
conversation: [{ role: customer|agent, message, timestamp }]
```

`workflow_type` is a free-form string populated from the agent's `name` in the registry (e.g., `"address_change"`, `"mail_hold"`). It is not a constrained enum — new agents automatically introduce new workflow types without changes to shared code.

Storage: SQLite (lightweight, no external DB needed).

---

## 9. Tech Stack

| Layer | Technology |
|-------|------------|
| Language | Python 3.12+ |
| Package manager | uv (`pyproject.toml`) |
| UI | Next.js 16 (React 19, TypeScript, Tailwind CSS v4) |
| Orchestrator agent | [Google ADK](https://google.github.io/adk-docs/) (`google-adk[a2a]`) |
| Execution agent 1 | Google ADK + USPS Addresses v3 |
| Execution agents 2-4 | [LangGraph](https://langchain-ai.github.io/langgraph/) (`StateGraph`) |
| Agent communication | [A2A Protocol v1.0](https://a2a-protocol.org/) (`a2a-sdk`) |
| LLM | Gemini platform (`gemini-3.8-flash`) |
| Channel Gateway | FastAPI (multichannel ingress) |
| Agent Registry | FastAPI (lightweight HTTP service) |
| Data storage | SQLite (via `sqlite3` stdlib) |
| Observability | OpenTelemetry (`none`, `console`, or `otlp` HTTP exporter) |

---

## 10. Configuration

- `config/customers.yaml` — pre-seeded synthetic customer data
- Agent URLs are **not** configured statically — agents self-register with the Agent Registry
- Environment variables for Gemini platform configuration (`GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GEMINI_MODEL`)
- Environment variable `REGISTRY_URL` (default `http://localhost:8000`) — used by agents to find the registry and by the command agent to query it
- Environment variable `COMMAND_AGENT_URL` (default `http://localhost:8100`) — used by the channel gateway to reach the command agent via A2A v1.0
