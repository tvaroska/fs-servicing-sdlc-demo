# Enrichment & Confirmation Protocol

## Problem

Customers submit incomplete or misspelled data. Examples:
- "Move me to 742 Evrgreen Ter, Springfeld" (typo in street and city, missing state and ZIP)
- "Hold mail starting next tuesday" (relative date, no end date)

Today the system either rejects the request or asks the customer for every missing field. We can do better: resolve what we can automatically, then confirm with the customer.

## Design: Two-Phase Execute with `needs_confirmation`

### Core Idea

Any execution agent can return a `needs_confirmation` status instead of `completed` or `failed`. This is a **protocol-level concept** — not specific to addresses. The command agent handles it generically, just like it already handles `approval_required` for high-risk operations.

### Flow

```
Customer: "move me to 742 Evrgreen Ter, Springfeld"
    │
    ▼
Command Agent (LLM extracts what it can)
    │  tool call: address_change(street="742 Evrgreen Ter", city="Springfeld",
    │             state="", zip_code="", effective_date="2026-03-24")
    ▼
Address Change Agent
    │  1. Detects incomplete/suspicious input
    │  2. Calls USPS Address Validation API
    │  3. Returns needs_confirmation response
    ▼
Command Agent receives:
    {
      "status": "needs_confirmation",
      "original":  {"street": "742 Evrgreen Ter", "city": "Springfeld", "state": "", "zip_code": ""},
      "suggested": {"street": "742 Evergreen Ter", "city": "Springfield", "state": "IL", "zip_code": "62704"},
      "confidence": 0.92,
      "message": "We resolved your address. Please confirm."
    }
    │
    ▼
Command Agent shows diff to customer:
    "I found this address: 742 Evergreen Ter, Springfield, IL 62704. Is this correct?"
    │
    ▼
Customer: "yes"
    │
    ▼
Command Agent calls address_change again with:
    {confirmed: true, ...suggested fields}
    │
    ▼
Address Change Agent: validates, processes, returns {status: "completed"}
```

### A2A Response Schema

New status value in execution agent responses:

```jsonc
// Phase 1 response — agent enriched the data, needs customer confirmation
{
  "status": "needs_confirmation",
  "original": { ... },       // what the customer/command agent sent
  "suggested": { ... },      // enriched/corrected version
  "changes": [               // human-readable list of what changed
    "Corrected street: 'Evrgreen' → 'Evergreen'",
    "Corrected city: 'Springfeld' → 'Springfield'",
    "Added state: IL",
    "Added ZIP code: 62704"
  ],
  "confidence": 0.92,        // geocoding confidence (0-1)
  "message": "We resolved your address. Please confirm."
}

// Phase 2 request — customer confirmed, execute for real
{
  "customer_id": "CUST001",
  "confirmed": true,          // <-- flag that skips enrichment
  "street": "742 Evergreen Ter",
  "city": "Springfield",
  "state": "IL",
  "zip_code": "62704",
  "effective_date": "2026-03-24"
}
```

### Where Each Piece Lives

#### 1. Execution Agent (e.g. `agents/address_change/`)

Implemented: **`agents/address_change/enrichment.py`**

Uses the USPS Address Validation API (v3) with OAuth2 client credentials. See the file for full implementation. Key details:

- OAuth token caching with automatic refresh
- Confidence scoring from USPS DPV confirmation codes (Y=0.98, D=0.85, S=0.75, N=0.40)
- Below-threshold confidence returns `enriched: False` instead of suggesting
- Builds human-readable change list comparing original vs USPS-standardized values

Modified: **`agents/address_change/agent.py`** `execute()` function:

```python
def execute(data: dict) -> dict:
    # Phase 2: confirmed data — skip enrichment, go straight to processing
    if data.get("confirmed"):
        return process_address_change(...)

    # Phase 1: check if enrichment is needed
    needs_enrichment = _is_incomplete_or_suspicious(data)
    if needs_enrichment:
        enrichment = await enrich_address(
            data.get("street", ""), data.get("city", ""),
            data.get("state", ""), data.get("zip_code", ""),
        )
        if enrichment["enriched"]:
            return {
                "status": "needs_confirmation",
                "original": {k: data.get(k, "") for k in ["street", "city", "state", "zip_code"]},
                "suggested": enrichment["suggested"],
                "changes": enrichment["changes"],
                "confidence": enrichment["confidence"],
                "message": "We resolved your address. Please confirm.",
            }

    # No enrichment needed or enrichment failed — validate as-is
    return process_address_change(...)
```

Where `_is_incomplete_or_suspicious` checks:
- Any of `zip_code`, `state`, `city` is empty → incomplete
- Future: heuristic checks for likely typos (optional, since USPS validation handles this)

#### 2. A2A Server (`agents/common/a2a_server.py`)

The `SimpleAgentExecutor` currently maps status to `completed` or `failed`. Add `needs_confirmation`:

```python
# In SimpleAgentExecutor.execute():
result = self._execute_fn(payload)

if result.get("status") == "needs_confirmation":
    status = TaskState.completed  # task itself succeeded; it's a valid response
    # The command agent interprets the status field in the data payload
```

Implemented: `SimpleAgentExecutor` now maps `needs_confirmation` → `TaskState.input_required`. The `DefaultRequestHandler` supports follow-up messages on non-terminal tasks, so confirmation → re-execute works via A2A.

#### 3. Command Agent (`agents/command/agent.py`)

The tool function already returns the raw dict from the A2A call. The LLM sees `{"status": "needs_confirmation", "suggested": {...}, "changes": [...]}` and naturally asks the customer to confirm.

Update the **instruction** to teach the LLM the confirmation protocol:

```python
"ENRICHMENT & CONFIRMATION:\n"
"- When a tool returns {status: 'needs_confirmation'}, the system has auto-corrected "
"or completed the customer's input.\n"
"- Show the customer what changed (use the 'changes' list) and the full suggested data.\n"
"- Ask them to confirm or correct.\n"
"- On confirmation, call the same tool again with the suggested values "
"AND include confirmed=true.\n"
"- On rejection, ask the customer for the correct information.\n"
```

#### 4. Input Schema Change (`agents/address_change/server.py`)

Relax `required` — the command agent should send what it has, not block on missing fields:

```python
_INPUT_SCHEMA = {
    "type": "object",
    "required": ["customer_id", "street", "effective_date"],  # minimal
    "properties": {
        "customer_id": {...},
        "street": {...},
        "city": {"type": "string", "description": "City name (optional — will be resolved if missing)"},
        "state": {"type": "string", "description": "State code (optional — will be resolved if missing)"},
        "zip_code": {"type": "string", "description": "ZIP code (optional — will be resolved if missing)"},
        "effective_date": {...},
        "confirmed": {"type": "boolean", "description": "Set to true when customer has confirmed enriched data"},
    },
}
```

### Generalization to Other Agents

The pattern is agent-agnostic. Any execution agent can:

1. Detect incomplete or suspicious input
2. Call a domain-specific enrichment source (USPS address validation, date parser, account lookup)
3. Return `{status: "needs_confirmation", original: {...}, suggested: {...}, changes: [...]}`

Examples:
- **Mail Hold agent**: "hold mail next week" → resolve to specific dates → confirm
- **Wire Transfer agent** (future): partial account number → lookup → confirm
- **Close Account agent**: verify account details before closing → confirm

The command agent handles all of these identically — it just shows the diff and asks for confirmation.

### Configuration

```env
# .env
USPS_CLIENT_ID=...          # USPS Web Tools API client ID
USPS_CLIENT_SECRET=...      # USPS Web Tools API client secret
USPS_BASE_URL=https://api.usps.com   # override for testing
ENRICHMENT_CONFIDENCE_THRESHOLD=0.7   # below this, ask customer instead of suggesting
```

If confidence is below threshold, the agent returns an error asking for better input instead of `needs_confirmation`.

### Implementation Status

All files below have been implemented:

| File | Status | Description |
|------|--------|-------------|
| `agents/common/config.py` | done | USPS config vars + confidence threshold |
| `agents/address_change/enrichment.py` | done | USPS Address API client + OAuth + change detection |
| `agents/address_change/agent.py` | done | Two-phase execute: enrich → confirm → process |
| `agents/address_change/server.py` | done | Relaxed required fields, added `confirmed` |
| `agents/command/agent.py` | done | Enrichment/confirmation protocol in LLM instruction |
| `tests/test_enrichment.py` | done | 11 tests with mocked USPS responses |

### Testing Strategy

- **Unit tests**: Mock USPS API responses (success, partial match, no match, API error, low confidence)
- **Two-phase flow**: incomplete → `needs_confirmation` → confirmed → `completed`
- **Edge cases**: Empty street, all fields present (no enrichment), token refresh

---

## Multi-Session per Customer

### Problem

Today the system enforces 1:1 customer-to-session mapping:

- **Command Agent**: `session_id = customer_id` — all messages from a customer share one LLM session
- **Gateway**: `_customer_tasks[customer_id] = task_id` — one active task per customer, last write wins

This breaks when a customer has multiple concurrent requests:
- Two address changes (home + office) submitted via email
- An open account request pending approval while the customer asks about mail hold on Slack
- A `needs_confirmation` enrichment waiting on one request while another is in progress

### Design: Session as a First-Class Entity

Decouple `session_id` from `customer_id`. A customer can have many sessions. Each session tracks one service request conversation (which may span multiple messages and channels).

```
customer_id: C-1001
  ├── session: sess-a1b2  (address change, started via email, in progress)
  ├── session: sess-c3d4  (mail hold, started via Slack, needs_confirmation)
  └── session: sess-e5f6  (open account, started via web, pending approval)
```

### Session Assignment Strategy

When a message arrives, the gateway must decide: **new session** or **existing session**?

#### Decision Flow

```
Incoming message
    │
    ├── Has explicit session_id in request? ──yes──> Use that session
    │
    ├── Channel provides thread context? ──yes──> Match to session by thread
    │   (email In-Reply-To, Slack thread_ts)
    │
    ├── LLM intent suggests continuation? ──yes──> Attach to matched session
    │   ("yes, confirm that address", "about my earlier request")
    │
    └── None of the above ──> Create new session (default)
```

#### 1. Default Assignment (New Session)

Any message that doesn't match an existing session starts a new one. This is the common case for:
- First message on any channel
- Email with no `In-Reply-To` header
- Web UI "New Request" button

```python
# Gateway creates a new session_id
session_id = str(uuid.uuid4())
```

#### 2. Channel-Native Threading

Channels that have built-in thread/conversation concepts provide the strongest signal:

| Channel | Thread Signal | How It Maps |
|---------|--------------|-------------|
| **Email** | `In-Reply-To` / `References` header | Gateway stores `message_id → session_id`; reply chains follow the same session |
| **Slack** | `thread_ts` (thread timestamp) | Gateway stores `thread_ts → session_id`; all messages in a Slack thread share a session |
| **Web UI** | Explicit session selector | UI sends `session_id` directly; user can switch between active sessions |
| **SMS** | None (no native threading) | Falls back to intent-based or default |

```python
# In adapter.normalize():
@dataclass
class InboundMessage:
    text: str
    channel: str
    channel_user_id: str
    message_id: str = ""
    thread_id: str = ""        # <-- new: channel-native thread identifier
    metadata: dict = {}
```

#### 3. Cross-Channel Continuation

A customer starts on email, continues on Slack. The Slack message doesn't have an email thread reference, but the customer says: *"about the address change I emailed about"*.

Two approaches (use both, in order):

**a. Explicit session reference**: UI/Slack bot shows active sessions. Customer picks one.

```
Bot: You have 2 active requests:
  1. Address change (started 10 min ago via email)
  2. Mail hold (started 2 min ago via web)
Reply with 1 or 2, or say "new" for a new request.
```

**b. LLM-based intent matching**: When the gateway can't resolve the session from channel context, it asks the command agent with the customer's active sessions as context. The LLM matches intent to session.

```python
# Gateway sends session resolution request to command agent
{
    "customer_id": "C-1001",
    "text": "yes, confirm that address",
    "resolve_session": true,
    "active_sessions": [
        {"session_id": "sess-a1b2", "workflow": "address_change", "status": "needs_confirmation", "summary": "Address change to 742 Evergreen Ter"},
        {"session_id": "sess-c3d4", "workflow": "mail_hold", "status": "in_progress", "summary": "Mail hold request"}
    ]
}

# Command agent returns:
{"resolved_session_id": "sess-a1b2", "confidence": 0.95}
```

For MVP, skip LLM-based resolution and use explicit session reference + channel threading only.

### Data Model Changes

#### Gateway: `ResponseRouter`

Replace 1:1 `_customer_tasks` with 1:many:

```python
class ResponseRouter:
    def __init__(self):
        self._routes: dict[str, RouteEntry] = {}
        # 1:many — customer can have multiple active sessions
        self._customer_sessions: dict[str, list[str]] = {}  # customer_id -> [session_ids]
        # Channel thread -> session mapping for threading
        self._thread_sessions: dict[tuple[str, str], str] = {}  # (channel, thread_id) -> session_id

    def register(self, session_id, customer_id, channel, thread_id=None, ...):
        self._routes[session_id] = RouteEntry(...)
        self._customer_sessions.setdefault(customer_id, []).append(session_id)
        if thread_id:
            self._thread_sessions[(channel, thread_id)] = session_id

    def resolve_session(self, customer_id, channel, thread_id=None) -> str | None:
        """Find existing session from thread context, or None for new session."""
        if thread_id:
            return self._thread_sessions.get((channel, thread_id))
        return None

    def get_active_sessions(self, customer_id: str) -> list[str]:
        """Return all active session_ids for a customer."""
        return self._customer_sessions.get(customer_id, [])
```

#### Gateway: `GatewayRequest` / `GatewayResponse`

```python
class GatewayRequest(BaseModel):
    text: str
    channel: str = "web"
    channel_user_id: str
    message_id: str = ""
    thread_id: str = ""          # <-- new: channel-native thread ID
    session_id: str | None = None  # <-- new: explicit session (from UI)
    metadata: dict = {}
    input_mode: str = "text"
    workflow_type: str | None = None
    form_data: dict | None = None

class GatewayResponse(BaseModel):
    response: str
    channel: str
    customer_id: str
    session_id: str              # <-- was task_id
    approval_form: dict | None = None
    active_sessions: list[dict] | None = None  # <-- new: for session picker UI
```

#### Command Agent: `SubmitRequest`

```python
class SubmitRequest(BaseModel):
    customer_id: str
    session_id: str              # <-- new: gateway provides this, no longer defaults to customer_id
    text: str = ""
    input_mode: str = "text"
    workflow_type: str | None = None
    form_data: dict | None = None
```

#### Command Agent: Session Handling

```python
# server.py /chat endpoint — use gateway-provided session_id
session = await session_service.get_session(
    app_name="command_agent",
    user_id=req.customer_id,       # customer still owns the session
    session_id=req.session_id,     # <-- now independent from customer_id
)
if not session:
    session = await session_service.create_session(
        app_name="command_agent",
        user_id=req.customer_id,
        session_id=req.session_id,
        state={"customer_id": req.customer_id},
    )
```

### Gateway Message Flow (Updated)

```
Incoming message (channel, channel_user_id, thread_id?, session_id?, text)
    │
    ▼
Identity resolution: (channel, channel_user_id) → customer_id
    │
    ▼
Session resolution (in order):
    1. Explicit session_id in request?        → use it
    2. thread_id present?                     → lookup (channel, thread_id) → session_id
    3. No match                               → generate new session_id
    │
    ▼
Forward to command agent with (customer_id, session_id, text)
    │
    ▼
Store/update route: session_id → (channel, channel_user_id, thread_id)
    │
    ▼
Return response + session_id to caller
```

### Interaction with Enrichment

Multi-session solves a key enrichment problem: `needs_confirmation` and `pending_approval` are now **per-session**, not per-customer.

```
Session sess-a1b2: address_change → needs_confirmation (waiting for "yes")
Session sess-c3d4: mail_hold → in_progress (asking for end date)

Customer on Slack: "yes, that address looks right"
  → thread_ts maps to sess-a1b2
  → confirmation goes to the right session
  → sess-c3d4 is unaffected
```

Without multi-session, the "yes" would land in the single shared session where it could be misinterpreted by the mail hold conversation.

### Session Lifecycle

```
             create              complete/expire
  ──────────> ACTIVE ─────────────> CLOSED
               │
               │ no messages for TTL
               ▼
             EXPIRED
```

- **TTL**: Sessions expire after 30 minutes of inactivity (configurable)
- **Completion**: Session closes when the execution agent returns `completed` or `failed` (and no enrichment loop is pending)
- **Cleanup**: Gateway periodically sweeps expired sessions from `_customer_sessions`

```python
SESSION_TTL_SECONDS = 1800  # 30 minutes

@dataclass
class RouteEntry:
    channel: str
    channel_user_id: str
    channel_message_id: str
    thread_id: str
    metadata: dict
    created_at: float          # time.monotonic()
    last_activity: float       # updated on each message
    status: str = "active"     # active | closed
```

### Edge Cases

| Scenario | Behavior |
|----------|----------|
| Customer sends message with no thread context and 1 active session | Create new session (don't guess). If channel supports it, show session picker. |
| Customer sends message with no thread context and 0 active sessions | Create new session (same as today) |
| Slack thread_ts maps to an expired session | Create new session, log warning |
| Email reply to a closed session | Reopen the session (customer may be following up on a completed request) |
| Form submission (approval) | Must include `session_id` — UI tracks this from the approval_form response |
| SMS (no threading) | Always default assignment unless explicit session reference is added (future: "reply 1 or 2") |

### Implementation Status

All files below have been implemented:

| File | Status | Description |
|------|--------|-------------|
| `agents/gateway/server.py` | done | Added `task_id` + `thread_id` to request/response, session resolution logic |
| `agents/gateway/response_router.py` | done | 1:many customer→sessions, thread→session index, TTL/cleanup |
| `agents/gateway/adapters/base.py` | done | Added `thread_id` to `InboundMessage` |
| `agents/command/a2a_executor.py` | done | Uses A2A `task_id` as ADK `session_id` instead of `customer_id` |
| `agents/command/agent.py` | no change | Tools and callbacks are session-agnostic (they use `tool_context.state`) |
| `tests/test_gateway.py` | done | 25 tests including concurrent sessions, thread resolution, TTL expiry |

### Migration

The change is backwards-compatible:
- If `session_id` is not provided in the request, the gateway generates one (same as creating a new session)
- Existing web UI continues to work — it just gets a `session_id` back in the response and should pass it on subsequent requests
- The command agent's `InMemorySessionService` already supports arbitrary session IDs — no change needed there

---

## Uniform A2A Protocol

### Problem

The gateway previously talked to the command agent via custom REST (`POST /chat`), while the command agent talked to execution agents via A2A JSON-RPC. Two protocols to maintain, debug, and trace. The custom REST endpoint also meant the command agent handled form routing inline — a responsibility that doesn't belong in the LLM orchestrator.

### Design: A2A Everywhere

All inter-service communication now uses the A2A JSON-RPC protocol:

```
Gateway ──(A2A message/send)──> Command Agent ──(A2A message/send)──> Execution Agents
```

### What Changed

#### Command Agent: A2A Server (`agents/command/server.py`)

Replaced the FastAPI `/chat` endpoint with an A2A server using:
- **`CommandAgentExecutor`** (`agents/command/a2a_executor.py`) — custom `AgentExecutor` that wraps the ADK `Runner`
- **`build_a2a_app_custom`** (`agents/common/a2a_server.py`) — builds an A2A Starlette app with a pre-built executor (vs `build_a2a_app` which wraps a sync function)

The command agent does **not** register with the agent registry — it is the orchestrator, not an execution agent.

#### CommandAgentExecutor Flow

```
A2A message/send arrives
    │
    ▼
Extract payload from DataPart: {customer_id, text, input_mode?, workflow_type?, form_data?}
    │
    ├── input_mode="form" → route directly to execution agent via send_a2a_direct()
    │
    └── input_mode="text" → run ADK Runner (LLM loop)
         │
         ├── LLM calls tool → before_tool_callback intercepts high-risk → pending_approval
         │
         └── Collect response text from events
    │
    ▼
Check session for pending_approval:
    ├── Yes → emit TaskState.input_required + approval_form in artifact
    └── No  → emit TaskState.completed + response text in artifact
```

#### Gateway: A2A Client (`agents/gateway/a2a_client.py`)

Replaced REST `POST /chat` calls with **A2A v1.0** `SendMessage` JSON-RPC (`A2A-Version: 1.0`):

```python
{
    "jsonrpc": "2.0",
    "method": "SendMessage",
    "params": {
        "message": {
            "messageId": "...",
            "role": "ROLE_USER",
            "taskId": "...",        # set for follow-ups, omitted for new
            "contextId": "CUST001", # customer_id = session context
            "parts": [{"data": {"customer_id": "CUST001", "text": "..."}}]
        }
    }
}
```

The client parses A2A responses to extract `task_id`, response text, and approval forms from task artifacts.

#### Gateway: Task Lifecycle (`agents/gateway/server.py`)

- New conversations: `task_id` comes from the A2A response (assigned by the command agent's A2A server)
- Follow-ups: gateway passes existing `task_id` to the A2A client
- Terminal states: gateway clears the task from `ResponseRouter` when A2A reports `completed`, `failed`, or `canceled`

#### Multi-Turn via A2A Task States

The `SimpleAgentExecutor` now supports `input_required` for enrichment:

| `execute_fn` returns | A2A Task State | Meaning |
|---------------------|----------------|---------|
| `status: "completed"` | `completed` | Done, terminal |
| `status: "needs_confirmation"` | `input_required` | Enriched data needs customer confirmation |
| `status: "error"` / other | `failed` | Terminal error |

The `DefaultRequestHandler` (from a2a-sdk) already supports follow-up messages on non-terminal tasks, so `input_required` → customer confirms → follow-up `message/send` to same `task_id` → `completed` works out of the box.

### Interaction with Multi-Session

A2A `task_id` is a natural session identifier:
- Each new `message/send` without a `task_id` creates a new A2A task = new session
- Follow-ups reference the existing `task_id` = same session
- The gateway's `ResponseRouter` tracks `task_id` per customer, maps channel threads to tasks

This aligns with the multi-session design: `task_id` replaces the invented `session_id`. Channel threading maps `(channel, thread_id) → task_id`.

### Key Insight: ADK's A2aAgentExecutor

Google ADK ships `A2aAgentExecutor` (`google.adk.a2a.executor`) that wraps an ADK `Runner` as an A2A executor. It handles session management, event conversion, and supports `input_required` via long-running functions. Our `CommandAgentExecutor` is simpler — it handles our specific needs (approval flow, form bypass, customer_id mapping) without depending on the experimental ADK A2A layer. If the ADK stabilizes its A2A support, we can migrate to it.
