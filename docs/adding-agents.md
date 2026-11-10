# Adding Specialist & Vendor Agents

Springfield Savings treats every specialist as an untrusted or least-privilege A2A v1.0 service governed by the catalog, declarative policy, and network zones. You can add **internal specialists** (any Python framework or language running inside an isolated `internal: true` network) or **external vendor agents** (running outside the bank behind `bank/egress`).

---

## 1. Servicing Protocol v1 Contract (`ext/servicing/v1`)

Every specialist exposes a standard A2A v1.0 server (`GET /.well-known/agent-card.json` and `POST /` JSON-RPC `SendMessage`) carrying capability extension URI:

`https://github.com/tvaroska/fs-servicing/ext/servicing/v1`

### 1.1 Agent Card Skill Metadata

Each skill in `capabilities.extensions[].params.skills[skill_id]` declares:

| Field | Type | Purpose |
| :--- | :--- | :--- |
| `display_name` | `string` | Human-readable label shown in `/services` and approval cards |
| `risk_tier` | `"low" \| "medium" \| "high" \| "critical"` | Default risk classification surfaced in catalog review |
| `modes` | `list["chat" \| "form"]` | Supported customer entry channels (defaults to `["chat", "form"]`) |
| `data_scope` | `list[string]` | Allowed field names when routed outside the bank via `bank/egress` |
| `disclosure` | `string` (optional) | Disclosure ID (e.g., `savings-v1`) displayed before customer consent |
| `input_schema` | JSON Schema `object` | Strict parameter schema (**never** include `customer_id`; mark account/card handles with `x-customer-handle: "account"` or `"card"`) |

### 1.2 Two-Phase Execution (`prepare` and `execute`)

`bank/orchestrator` sends `ServicingPayload` (`mode`, `skill`, `values`) inside a message `DataPart` and attaches request-level metadata (`SendMessageRequest.metadata`) under `fs.*`:

- `fs.identity`: Ed25519 JWS (`x-fs-identity`) for internal specialists (stripped by `bank/egress` for external vendors)
- `fs.approval`: Single-use Ed25519 JWS (`x-fs-approval`) on `"execute"` when required by `config/policy.yaml`
- `fs.request_id`: `req_<ulid>` correlation ID
- `fs.conversation_id`: `conv_<ulid>` session ID

Your specialist returns a `DataPart` matching `ServiceResult` (`bank/common/servicing.py`):

- On **`prepare` (`payload.mode == "prepare"`)**:
  - `status="input_required"` + `question` -> asks the customer a clarifying question on the same `specialist_task_id`.
  - `status="ready"` + canonical `values` + `facts` -> ready for policy evaluation and customer/staff sign-off.
  - `status="refused"` + `code` + `errors` -> deterministic validation or business-rule refusal.
- On **`execute` (`payload.mode == "execute"`)**:
  - Verify `fs.approval` (`verify_approval_token` with `expected_action` and `expected_values`) whenever policy requires approval.
  - Call `bank/core` passing `x-fs-agent-key`, `x-fs-identity`, `x-fs-approval`, `x-fs-request-id`, and `x-fs-idempotency-step`.
  - Return `status="completed"` with `receipt`.

---

## 2. Adding an Internal Bank Specialist (Python)

1. **Create `specialists/<your_agent>/`:**
   - Implement your domain logic using plain Python (`specialists/mail_hold/`), Google ADK `LlmAgent` (`specialists/address_change/`), Google ADK `Workflow` + `FunctionNode` (`specialists/close_account/`), or compiled LangGraph `StateGraph` (`specialists/open_account/`).
   - Wrap it in `ServicingAgentExecutor` and `create_servicing_app` (`bank/common/a2a_server.py`), which automatically logs inbound A2A calls (`POST /agent-inbound`) to `bank/records` so `auditor_check.py` reconciles `agent_outbound == agent_inbound`.
2. **Declare Policy & Templates:**
   - Add the action rule (`none`, `consent`, `otp`, `staff`, `callback_required`, and `plan_order`) to [`config/policy.yaml`](../config/policy.yaml).
   - Add deterministic receipt and refusal formatting to [`bank/orchestrator/templates.py`](../bank/orchestrator/templates.py).
3. **Provision Least-Privilege Keys & Isolated Network:**
   - Register the agent's core banking scopes in [`scripts/gen_keys.py`](../scripts/gen_keys.py) so `secrets/services/<your_agent>.yaml` receives only its own `agent_key` and `records_service_key` (plus `model_key` or `egress_key` only if needed).
   - Add a dedicated `internal: true` bridge network `sp_<your_agent>` in [`docker-compose.yaml`](../docker-compose.yaml) and mount only `./secrets/services/<your_agent>.yaml` + `.ed25519.pub` public keys (enforced by `test_compose_secret_mounts_least_privilege`).
4. **Register & Approve in the Catalog:**
   - Add the service URL and image digest to [`scripts/register_agents.py`](../scripts/register_agents.py). New or changed digests land in `pending` until reviewed by `dana` (`risk`) and second-approved by `coo` (`/staff/catalog`).
5. **Add Contract & Scenario Tests:**
   - Add protocol fixtures in `tests/unit/test_specialists.py` and an end-to-end scenario in `tests/scenarios/` asserting on `bank/records`.

---

## 3. Adding an External Vendor Agent (TypeScript or Any Language)

`vendor/card_services/` shows how a third-party processor runs outside the bank in TypeScript (`@a2a-js/sdk` + `jose`) with zero code shared with `bank/`:

1. **Sign the Vendor Agent Card (Ed25519 Flattened JWS):**
   - Generate a vendor Ed25519 keypair and register only the public key path and pinned URL in [`config/vendors.yaml`](../config/vendors.yaml).
   - Compute canonical JCS/sorted-key JSON of the `AgentCard` (excluding `signatures`) and attach an A2A v1.0 `AgentCardSignature` (`protected`, `signature`) under `card.signatures` (see [`vendor/card_services/src/card.ts`](../vendor/card_services/src/card.ts)).
2. **Authenticate Bank Egress Calls & Expose `/reconciliation`:**
   - Require the shared vendor credential on inbound A2A calls (`Authorization: Bearer <credential>` attached by `bank/egress`).
   - Store state against opaque tokens (`card_token`, `vcall_<ulid>`) — never accept raw PANs or bank `customer_id`s.
   - Expose a read-only reconciliation summary (`GET /reconciliation`) so `scripts/auditor_check.py` (routing via `bank/egress`) can cross-check bank records against vendor state.
3. **Allowlist the Route in `config/egress.yaml`:**
   - Add the vendor destination and permitted callers (`orchestrator`, `auditor`) in [`config/egress.yaml`](../config/egress.yaml). Any unlisted destination or unapproved field is refused with `403` and recorded as `blocked_attempt`.
4. **Onboard via Four-Eyes Catalog Review (`/staff/catalog`):**
   - Upload the signed JSON Agent Card in `/staff/catalog` (or via `POST /catalog/vendor-cards`).
   - Sign in as `dana` (`risk`) to assign per-skill `approved_scopes` (for example, granting `mailing_address` to `replace_card` only, never `*`).
   - Sign in as `coo` to review any `broad_personal_data` flag and click **Second Approve (Go Live)**.
