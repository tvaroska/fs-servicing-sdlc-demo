# Adding New Agents

The platform supports adding new service workflows without modifying the Command Agent, Channel Gateway, Agent Registry, or Web UI. This guide walks through the process.

## How It Works

Each specialist agent is an independent microservice that:

1. Self-registers its A2A Agent Card (`extensions.display_name`, `extensions.risk_level`, `extensions.input_schema`) with the Agent Registry (`:8000`) on startup
2. Sends 30-second heartbeat signals (`POST /agents/{name}/heartbeat`)
3. Serves **A2A Protocol v1.0** (`SendMessage` JSON-RPC + `/.well-known/agent-card.json`, with v0.3 compatibility enabled)

When a new agent registers, the rest of the platform picks it up automatically:
- The **Command Agent** discovers it within 30 seconds and synthesizes a typed Gemini function tool
- The **Web UI** renders it in the **Services** directory with a dynamically generated form
- If `risk_level="high"`, free-text chat requests automatically pause for structured customer approval

## Step-by-Step

### 1. Create the Agent Directory

Create a new package under `agents/`:

```
agents/
  my_new_agent/
    __init__.py
    agent.py      # Validation & execution pipeline (plain Python or LangGraph StateGraph)
    server.py     # A2A v1.0 server, Agent Card, and Registry registration
```

### 2. Implement the Business Logic (`agent.py`)

Write an `execute(data: dict) -> dict` function (or compiled `langgraph.graph.StateGraph` wrapped by `execute`):

```python
def execute(data: dict) -> dict:
    """Process a service request.

    Args:
        data: Dictionary matching your input_schema, plus customer_id
              (injected server-side by the Command Agent).

    Returns:
        Dictionary with "status" in {"completed", "needs_confirmation", "error"}.
    """
    customer_id = data.get("customer_id", "")
    if not customer_id:
        return {"status": "error", "message": "customer_id is required"}

    if not data.get("required_field"):
        return {"status": "error", "message": "required_field is required"}

    return {
        "status": "completed",
        "customer_id": customer_id,
        "message": "Request processed successfully",
    }
```

### 3. Set Up the A2A v1.0 Server (`server.py`)

Use `build_a2a_agent_card`, `build_sdk_agent_card`, and `build_a2a_app` from `agents.common.a2a_server`:

```python
from agents.common.a2a_server import (
    build_a2a_agent_card,
    build_a2a_app,
    build_sdk_agent_card,
)
from agents.common.config import get_self_url
from agents.common.logging import setup_logging
from agents.common.metrics import setup_metrics
from agents.common.tracing import setup_tracing

from .agent import execute

AGENT_NAME = "my_new_agent"
PORT = 8205

setup_logging(AGENT_NAME)
setup_tracing(AGENT_NAME)
setup_metrics(AGENT_NAME)

_INPUT_SCHEMA = {
    "type": "object",
    "required": ["customer_id", "required_field"],
    "properties": {
        "customer_id": {
            "type": "string",
            "description": "System-provided customer identifier",
            "x-internal": True,
        },
        "required_field": {
            "type": "string",
            "description": "What this field is for",
        },
        "optional_field": {
            "type": "number",
            "description": "An optional numeric field",
            "default": 0,
        },
    },
}

AGENT_CARD = build_a2a_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Clear, specific description of what this specialist handles",
    display_name="My New Agent",
    risk_level="low",  # "low" or "high"
    input_schema=_INPUT_SCHEMA,
)

_sdk_card = build_sdk_agent_card(
    name=AGENT_NAME,
    url=get_self_url(PORT),
    version="1.0.0",
    description="Clear, specific description of what this specialist handles",
    display_name="My New Agent",
    risk_level="low",
    input_schema=_INPUT_SCHEMA,
)

app = build_a2a_app(
    agent_card=_sdk_card,
    execute_fn=execute,
    agent_name=AGENT_NAME,
    port=PORT,
    registry_card=AGENT_CARD,
)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
```

### 4. Write Tests

Create `tests/test_my_new_agent.py`:

```python
from agents.my_new_agent.agent import execute


def test_execute_success():
    result = execute({"customer_id": "CUST001", "required_field": "example"})
    assert result["status"] == "completed"


def test_execute_missing_field():
    result = execute({"customer_id": "CUST001"})
    assert result["status"] == "error"
```

Run the test suite:

```bash
uv run pytest tests/test_my_new_agent.py -v
```

### 5. Add to Startup & Docker Compose

Add the service to `scripts/run_all.sh` and `docker-compose.yaml`, then verify discovery:

```bash
bash scripts/run_all.sh
curl -s http://localhost:8000/agents | python3 -m json.tool
```

## Agent Metadata Reference

### Input Schema

The `input_schema` follows [JSON Schema](https://json-schema.org/) and drives three consumers simultaneously:

1. **Command Agent** — builds typed Gemini tool signatures via `inspect.Parameter`
2. **Web UI** — renders `Services` input forms and high-risk chat approval cards
3. **Specialist Agent** — documents expected payload structure

| JSON Schema Property | UI Renders As | Notes |
| :--- | :--- | :--- |
| `"type": "string"` | Text input | Supports `pattern` validation |
| `"type": "string", "enum": [...]` | Select dropdown | Enumerated options |
| `"type": "number"` / `"integer"` | Number input | Supports `minimum` |
| `"type": "string", "format": "date"` | Date picker | ISO `YYYY-MM-DD` |
| `"type": "boolean"` | Checkbox | Coerced to `bool` |
| `"x-internal": true` | _Hidden in UI_ | Reserved for system-injected fields (`customer_id`, `confirmed`) |

### Risk Levels

| Level | Behavior |
| :--- | :--- |
| `low` | Conversational requests execute immediately once required fields are collected (or confirmed after enrichment). |
| `high` | Free-text chat requests pause (`TASK_STATE_INPUT_REQUIRED`) and render an editable approval card in the UI. Direct `Services` form submissions execute immediately. |
