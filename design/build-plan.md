# fs-servicing: build plan v2 (for story v6)

**Source of truth:** [story.md](story.md), version 6. Every promise (G1–G7) and every scene in the story maps to tests (§9).

**v2 changes.** A fresh-context review against the installed packages found six problems; all six fixes are applied here:

1. Specialists use our own A2A executor instead of ADK `to_a2a`.
2. P1–P10 are now defined (§7).
3. The location of request metadata and the agent-card signature format are corrected.
4. Execute steps are idempotent, so a retry never moves money twice.
5. Multi-step plans run one action at a time, in policy order.
6. Dependencies are listed, the story now matches the records service, and the screenshots stay until Pass D.

**Rough size:** 2–3 weeks of focused work, split into five passes. Each pass ends with green gates and a working subset of the demo.

## 0. Ground rules

- **The repo stays honest at every step.** Each pass updates the README's real/simulated table. Nothing is claimed before a scenario test proves it.
- **Workspace rules:**
  - Gate with `proj-test fs-servicing`.
  - Commit with pathspecs.
  - CI runs on Cloud Build only.
  - Data stays synthetic and public-safe.
  - Diagrams are Mermaid only.
  - Storage goes through a `StorageBackend` Protocol on SQLAlchemy 2.0 Core (SQLite by default).
  - Commit `uv.lock`.
  - Ruff uses the full rule set: `E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`.
  - mypy runs on `bank/` and `specialists/`.
- **Each pass starts with a short design check of its slice** (function-level). If that check changes a contract in §2, record the change in `DECISIONS.md`.
- **Fix the workspace runner.** `proj-test fs-servicing` should use the repo's own `.venv` (`uv sync --frozen`), stop borrowing `docubridge/.venv`, and add mypy.

## 1. Target layout

```text
bank/                      # the bank's platform (Python package)
  common/                  # ids, identity + approval tokens, servicing protocol, A2A helpers, money, store, logging
  channel/                 # channel service (replaces agents/gateway)
  orchestrator/            # Google ADK orchestrator (replaces agents/command)
  control_plane/           # catalog, policy, approvals + tokens, one-time codes, staff queue (replaces agents/registry)
  records/                 # signed audit trail, model / outside / agent call logs, notices, write-once anchors
  core/                    # simulated core banking (accounts, cards, receipts)
  egress/                  # egress guard (vendor agents + USPS)
specialists/
  address_change/          # Google ADK LlmAgent
  mail_hold/               # plain Python
  open_account/            # LangGraph StateGraph
  close_account/           # Google ADK Workflow
vendor/card_services/      # TypeScript card vendor agent (separate "company": no imports from bank/)
model_gateway/             # LiteLLM proxy config + hooks
ui/                        # Next.js: customer app, staff console, BFF route handlers
config/                    # customers, staff, policy, egress, vendors, sanctions, address fixture, disclosures, scripted model
scripts/                   # gen_keys, register_agents, auditor_check, demo, screenshots, spike
tests/                     # unit/, contracts/, regression/, scenarios/, docs/
docs/
```

Python packages: `bank` and `specialists` (set in `pyproject.toml`, `[tool.hatch.build.targets.wheel] packages`). The package can't be called `platform`, because that name shadows the standard-library module.

**Default ports** (each can be overridden with `PORT`):

| Service | Port |
| :--- | :--- |
| web | 3000 |
| control plane | 8000 |
| records | 8010 |
| core | 8020 |
| egress | 8030 |
| orchestrator | 8100 |
| address | 8201 |
| mail hold | 8202 |
| open account | 8203 |
| close account | 8204 |
| channel | 8300 |
| card vendor | 8401 |
| model gateway | 4000 |

## 2. Shared contracts (`bank/common/`)

### 2.1 Ids and headers (`ids.py`)

| Id | Format | Minted by | Meaning |
| :--- | :--- | :--- | :--- |
| `request_id` | `req_<ulid>` | Channel service, when a message or form starts a new request | One customer outcome |
| `conversation_id` | `conv_<ulid>` | Channel service | One chat. Used as the A2A `contextId` from channel to orchestrator and as the ADK session id |
| `trace_id` | W3C `traceparent` | OpenTelemetry | One call chain. Add the `opentelemetry-instrumentation-{httpx,starlette,fastapi}` dependencies explicitly |
| `vendor_call_id` | `vcall_<ulid>` | Egress guard | The only id a vendor ever sees |

- **Internal HTTP headers:** `x-fs-request-id`, `x-fs-conversation-id`, `traceparent`.
- **Calls to the model gateway:** `x-litellm-spend-logs-metadata: {"request_id","conversation_id","agent"}`.

### 2.2 Identity token (`identity.py`)

- **Format:** compact JWS, EdDSA (Ed25519). Python uses PyJWT with `cryptography`; TypeScript uses `jose`.
- **Issued by:** the web server's BFF at login.
- **Claims:**
  - `iss="springfield-web"`, `aud="springfield-bank"`
  - `sub`: customer id or staff id
  - `role` ∈ {`customer`, `ops`, `risk`, `coo`, `auditor`}
  - `sid`, `iat`
  - `exp`: 15 minutes after issue
- **Verified by:** the channel service, the control plane (staff endpoints), records (staff reads) and core banking (customer scope).
- **Keys:** `secrets/web_identity.ed25519` (private, held only by the web server) and `.pub` (public, for everyone else). `scripts/gen_keys.py` creates every key, and `secrets/` is gitignored.

### 2.3 Approval token (`approval.py`)

- **Format:** JWS signed with the control plane's Ed25519 key.
- **Claims:**
  - `iss="springfield-control-plane"`
  - `aud`: the specialist's name
  - `jti`: `appr_<ulid>`
  - `sub`: customer id
  - `act`: the action
  - `vals`: SHA-256 of the **canonical JSON of the exact values**, including any transfer destination
  - `steps`: e.g. `[{"type":"consent","at":…},{"type":"otp","at":…},{"type":"staff","by":"priya","callback":"reached","at":…}]`
  - `policy`: SHA-256 of the policy file
  - `req`: the request id
  - `exp`: 10 minutes after issue
- **Canonical JSON:** sorted keys, no whitespace, decimals as strings with 2 decimal places, ISO-8601 dates.
- **Checked twice:** the specialist checks the signature, the `aud` and that the values hash matches. Core banking checks the same things again.
- **One approval covers the steps of one action, and each step runs at most once.** Every core banking call carries an idempotency key `(jti, step)`, for example `(appr_…, "transfer")` and `(appr_…, "close")`. If the same key arrives again, core returns the **original receipt** and makes no new change. If the values hash differs, the call is refused. Once the token expires, no new steps can start. This keeps retries safe for the LangGraph and ADK Workflow specialists (§3.8).

### 2.4 Servicing protocol v1: prepare → approve → execute (`servicing.py`)

Every specialist follows this protocol, internal or vendor.

**The message.** An A2A `SendMessage` carrying one data part:

```json
{"mode": "prepare|execute", "skill": "close_account", "values": {...}}
```

**Request metadata.** The request-level `SendMessageRequest.metadata` (`params.metadata`) carries `fs.identity`, `fs.approval` (only when needed), `fs.request_id` and `fs.conversation_id`. In a2a-sdk 1.1.2 this is the field `RequestContext.metadata` returns; `message.metadata` is not used. On calls to vendors, the egress guard replaces all of it with `vendor.call_id` and adds the bank's credential header.

**One executor for all Python specialists: `ServicingAgentExecutor`** (`bank/common/a2a_server.py`). Do **not** use ADK `to_a2a` for specialists. Checked in google-adk 2.11.0, it doesn't fit this protocol for three reasons:

- Generic A2A data parts become inline blobs, which `FunctionNode` doesn't unpack.
- Workflow outputs without content produce no artifacts.
- `INPUT_REQUIRED` is only raised for long-running function tools.

The executor:

- reads the data part and the request metadata;
- for plain-function specialists, calls the function;
- for ADK specialists, drives a `Runner` over the `LlmAgent` or `Workflow`, passing values as `state_delta` and keeping the ADK session keyed by the A2A task id;
- relays a specialist's question to the caller as `TaskUpdater.requires_input()` and resumes on the next message for that task;
- always writes `ServiceResult` as a `DataPart` artifact;
- logs every inbound call to records.

**Prepare** has no side effects.
- It can ask questions through A2A `input-required` turns on the same task.
- It finishes with `ServiceResult{status:"ready", values, facts, display}`. The `values` are the exact values the customer will approve.

**Execute** does the work.
- It needs `fs.approval` whenever the policy asks for one.
- The specialist verifies the token, then calls core banking with the identity token, the approval token and its own agent key.
- It returns `ServiceResult{status:"completed", receipt}` or `{status:"refused", code, errors}`.

**Errors.** `ServiceResult` is a Pydantic model shared by all Python services; the vendor's TypeScript code has a matching interface. A JSON-RPC error or a failed task state is **always a failure**. This fixes review defects P4 and P5.

### 2.5 Servicing agent-card extension (`servicing.py`)

The extension lives in `capabilities.extensions[]`:

- `uri`: `https://github.com/tvaroska/fs-servicing/ext/servicing/v1`
- `required`: `true`
- `params`:
  - `display_name`, `owner`, `risk_tier`
  - `skills`: for each skill, `{input_schema, data_scope:[fields], modes:["prepare","execute"]}`

Vendor cards also carry A2A `signatures`. These follow the `AgentCardSignature` structure: a flattened JWS with `protected`, `signature` and an optional `header`, computed over the canonical JSON of the card **excluding** the `signatures` field and signed with the vendor key listed in `config/vendors.yaml`. The registry-only dict card and `build_sdk_agent_card`'s `del input_schema` both go away.

### 2.6 Audit event and receipt (`records` schema)

**Event fields:**

```json
{"seq":…, "at":…, "request_id":…, "conversation_id":…, "trace_id":…, "type":…,
 "actor":{"kind":"service|customer|staff","id":…}, "data":{…}, "versions":{…},
 "prev_hash":…, "hash":…, "sig":…}
```

- `data` never holds free text from the customer.
- `versions` holds the policy hash, the model alias and upstream, each agent's card SHA, and image digests.

**Event types:**

| Area | Types |
| :--- | :--- |
| Request flow | `request_started`, `plan_made`, `policy_decided` |
| Approvals | `approval_requested`, `consent_given`, `otp_sent`, `otp_failed`, `otp_locked`, `staff_callback_logged`, `staff_decision`, `token_issued` |
| Agents and results | `agent_called`, `agent_result`, `receipt` |
| Customer contact and escalation | `notice_sent`, `handoff_opened`, `fraud_case_opened`, `blocked_attempt` |
| Catalog | `catalog_registered`, `catalog_reviewed`, `catalog_sent_back`, `catalog_second_approval`, `catalog_suspended` |
| Records | `anchor_written` |

**Receipt fields:** `{receipt_id, action, customer_id, before, after, at, approval_jti}`.

### 2.7 Policy file (`config/policy.yaml`)

```yaml
version: 1
otp: {digits: 6, attempts: 3, ttl_seconds: 300, valid_for_plan_minutes: 10}
plan_order: [address_change, mail_hold, freeze_card, open_account, close_account]
actions:
  freeze_card:    {steps: []}
  mail_hold:      {steps: [], limits: {min_days: 1, max_days: 90}}
  address_change: {steps: [consent, otp], confirm_if_corrected: true, notify_old_address: true}
  open_account:   {steps: [consent], disclosure: savings-v1, staff_if: ["deposit >= 25000"], stop_if: ["sanctions_hit"]}
  close_account:  {steps: [consent, otp], staff_if: ["balance >= 1000", "address_changed_days < 30"],
                   stop_if: ["reason == 'fraud'"], payout: on_file_only, callback_required: true}
```

- **Conditions** go through a small evaluator over known facts only: deposit, balance, address_changed_days, reason, sanctions_hit. It never calls `eval`.
- **Plan order and the step-up window.** Actions in one plan run in `plan_order`, so changes to customer details happen before any action whose policy depends on them. In use case 3, the address change is executed before the closure's policy decision, which is why "address changed today" appears as a reason. A one-time code that succeeded counts as the `otp` step for the rest of the same plan for `valid_for_plan_minutes`.
- **Reasons** in decisions are rendered from those conditions, e.g. "balance $5,200 is $1,000 or more".

### 2.8 Money and handles (`money.py`)

- **Money:** `Decimal` everywhere, finite, positive, quantized to 2 decimal places. `NaN` and infinity are refused (review defect P7).
- **Handles:** core banking issues each customer's handles, e.g. "checking ending 1001" or "credit card ending 4821". The orchestrator offers them to the model as `Literal[...]` choices.
- **`find_account(description)` tool:** the model is told to use it whenever the customer names an account that isn't in the list. When nothing matches, the tool records a `blocked_attempt`, so refusals are always visible.

## 3. Components

### 3.1 Records (`bank/records/`)

Separate from the control plane, so that whoever runs the control plane can't rewrite the trail.

| Part | Content |
| :--- | :--- |
| Files | `server.py`, `store.py` (tables: `events`, `model_calls`, `outside_calls`, `agent_outbound`, `agent_inbound`, `notices`), `chain.py` (hash chain + Ed25519 signature with `secrets/records_signing.ed25519`), `anchor.py`, `retention.py` |
| API | `POST /events`, `/model-calls`, `/outside-calls`, `/agent-outbound`, `/agent-inbound`, `/notices` (each service authenticates with a static key from `secrets/service_keys.yaml`). `GET /requests/{id}` (full timeline). `GET /verify` (recomputes the chain and signatures and compares them with the anchors). `POST /anchor` (appends the chain head to `data/anchors/anchors.log`). `GET /notices?customer=` (feeds the phone and mail panels). |
| Rules | **There are no update or delete routes.** Prompts are readable only by `risk` and `auditor`, and `ops` sees queue-related events only. Model prompts are purged after 90 days (config). Customer ids in app logs are hashed with HMAC. |
| Tests | Changing any row makes `verify` fail. A rewritten chain no longer matches the anchor. A route-table test proves there are no update or delete endpoints. Retention purge works. Role checks work. |

### 3.2 Control plane (`bank/control_plane/`)

| Part | Content |
| :--- | :--- |
| Files | `server.py`, `catalog.py`, `policy.py`, `approvals.py`, `otp.py`, `queue.py`, `store.py` |
| Catalog API | `POST /catalog/register`: deploy-time registration of internal agents with card and image digest; stays approved only if both are unchanged. `POST /catalog/vendor-cards`: staff upload; verifies the card's JWS against `config/vendors.yaml`. `POST /catalog/{name}/review`: `risk` only; decision plus data scope per skill. `POST /catalog/{name}/second-approval`: `coo` only; approve, or send back with a reason. `POST /catalog/{name}/suspend`. `GET /catalog/approved`. `GET /catalog/revoked-keys`. |
| Approvals API | `POST /policy/decide`. `POST /approvals` (created by the orchestrator with exact values). `POST /approvals/{id}/consent` (channel service). `POST /approvals/{id}/otp/send` and `/otp/verify`. `POST /approvals/{id}/staff`. `GET /approvals/{id}` (status, plus the token once all steps are done). |
| Queue API | `GET /queue` (`ops`). `POST /queue/{id}/callback`. `POST /queue/{id}/decide`. `POST /handoffs` with tag `handoff`, `complaint`, `possible_takeover`, `fraud_case`, `vendor_unavailable` or `sanctions_review`. |
| Rules | The rules in §5. The second approver must be a different person from the reviewer. Suspension puts the agent's model, core and egress keys on the revoked list, and other services cache that list for 2 seconds. A changed card SHA or image digest sets the agent back to pending. |
| Tests | Table-driven policy decisions; the approval state machine; one-time code retry and lockout; the call-back gate; the catalog lifecycle, including send-back and suspension; token claims. |

### 3.3 Core banking, simulated (`bank/core/`)

| Part | Content |
| :--- | :--- |
| Files | `server.py`, `store.py`, `seed.py` (loads `config/customers.yaml`), `auth.py`, `handles.py`, `rules.py` |
| API | `GET /customers/{id}/handles`. `GET /customers/{id}/facts` (balances, days since the last address change). `POST /customers/{id}/address`. `POST /customers/{id}/mail-hold`. `POST /accounts/open`. `POST /accounts/{id}/transfer`. `POST /accounts/{id}/close`. `POST /cards/{id}/cancel`. `GET /reconciliation/cards`. |
| Rules | Every call needs a per-agent key with scopes (`secrets/agent_keys.yaml`). Customer-scoped calls need the identity token. Mutations covered by the policy need an approval token whose values hash matches the request and which hasn't been used. Payouts go only to the same customer's accounts. Amounts above the balance get `insufficient_funds` with the available balance. Every refusal writes a `blocked_attempt`. Every mutation returns a receipt and writes a `receipt` event. |
| Tests | An auth matrix: missing identity, wrong customer, missing, expired or replayed token, wrong values hash, revoked key, all refused and recorded. Insufficient funds. Payout not on file. Closing with a balance moves the money. The linked debit card gets cancelled. |

### 3.4 Channel service (`bank/channel/`, replaces `agents/gateway`)

| Part | Content |
| :--- | :--- |
| Files | `server.py`, `conversations.py` (SQLite store, 30-minute idle TTL), `orchestrator_client.py` |
| API | `POST /conversations`. `POST /conversations/{id}/messages` (text or form). `GET /conversations/{id}/updates` (polled by the UI). `POST /conversations/{id}/consent`. `POST /conversations/{id}/otp`. `POST /conversations/{id}/handoff`. |
| Rules | Identity comes **only** from `x-fs-identity`; a client-supplied customer id is never trusted. The service records consent and one-time codes through the control plane. When an approval completes, it sends `{"event":"approval_ready","approval_id"}` to the orchestrator on the same task. The adapters package and `ResponseRouter` are deleted. |
| Tests | Identity is required. Form data can't change the customer (regression P3). Updates arrive across turns. Approval-ready resumes the request. |

### 3.5 Orchestrator (`bank/orchestrator/`, replaces `agents/command`)

| Part | Content |
| :--- | :--- |
| Files | `agent.py`: `LlmAgent` whose model is `LiteLlm(model="openai/"+FS_MODEL, api_base=FS_MODEL_GATEWAY_URL, api_key=FS_MODEL_GATEWAY_KEY)`, with tools `ServicingToolset` and `find_account`. `toolset.py`: `ServicingToolset(BaseToolset)`. `dispatch.py`. `executor.py`. `templates.py`. |
| Toolset | Reads approved catalog entries (cached for 2 seconds) and this customer's handles. Builds **async** tools whose schemas leave out identity and internal fields, with enums as `Literal` and handles as `Literal`. There is no global mutation of `root_agent`. |
| Dispatch | Prepare (direct A2A for internal agents; through the egress guard for vendors) → `policy/decide` → one of three paths: stop (handoff or fraud case); no steps (execute with the identity token); or steps needed (create an approval and return an approval card: exact values, reasons, required steps, disclosure). Every call is logged to records `agent-outbound`. |
| Executor | The ADK session is keyed by `conversation_id`. The task goes to `input-required` for questions, consent, one-time codes and staff waits, and resumes on `approval_ready`. A timeout becomes a failure with a message (P9). Errors become failures (P4, P5). `plan_made` records multi-tool plans (use case 3). |
| Plan queue | When the model asks for several actions in one turn, the executor stores a **step queue** in session state: `pending_plan` (the actions sorted by the policy's `plan_order`) and `active_step` = `{action, values, specialist, specialist_task_id, approval_id, phase}`. `phase` is one of `preparing`, `awaiting_customer`, `awaiting_staff`, `executing`, `done`, `stopped`. Each action finishes prepare → approve → execute before the next one is prepared. A question from a specialist is relayed to the customer, and the answer goes back on the same `specialist_task_id`. If an action stops (fraud, sanctions, lockout), the rest of the plan is reported to the customer and not run. |
| Templates | Confirmations, refusals and retry texts are built from receipts and refusal codes, never from model text. That includes "That code didn't match. N tries left." and "You have $X in <handle>. Did you mean $Y?" |
| Tests | Schemas never contain customer ids (regression P2). Handles are scoped. Memory carries across turns (P1). Compound plans call three tools. A `find_account` miss is recorded. Tools never block the event loop (P10). |

### 3.6 Model gateway (`model_gateway/`)

| Part | Content |
| :--- | :--- |
| Files | `config.yaml` (one alias, `fs-default`, mapped to `os.environ/FS_MODEL_UPSTREAM`; location `FS_MODEL_LOCATION`, default `us-central1`). `custom_auth.py` (static per-agent keys from `secrets/model_keys.yaml`; refuses revoked keys). `masking.py` (pre-call hook masking card-number and full account-number patterns). `records_logger.py` (success and failure callbacks post to records `/model-calls` with the ids). `scripted.py` (a `CustomLLM` provider that replays `config/scripted_model/*.yaml`). `Dockerfile` (built **from a pinned LiteLLM image tag**). |
| Rules | Only the `fs-default` alias exists. The gateway holds the only model credentials. If the day-1 spike forces the Gemini pass-through, masking and pinning must be enabled on that route too. |
| Tests | Unit tests for masking, the auth mapping, the scripted provider's tool calls and the logger payload. The real proxy runs in the compose end-to-end job. |

### 3.7 Egress guard (`bank/egress/`)

| Part | Content |
| :--- | :--- |
| Files | `server.py` (FastAPI + httpx), `rules.py` (`config/egress.yaml`: allowed destinations for each source key), `vendor_auth.py`, `usps.py` (host `https://apis.usps.com`; city+state or ZIP required) |
| API | `POST /vendor/{agent}/a2a` (orchestrator only). `GET /usps/address` (address agent only). |
| Rules | Only approved, unsuspended vendor agents. Fields sent must fit inside the skill's approved data scope. Our ids are stripped and `vendor.call_id` is added. The vendor credential is attached here. Every outside call is logged to records with **field names only**. Anything else gets a 403 plus a `blocked_attempt`. |
| Tests | Allowlist matrix. Over-shared fields are refused and recorded. Ids are rewritten. Suspended vendors are refused. |

### 3.8 Specialists and the vendor agent

**Address Change** (`specialists/address_change/`, ADK)
- **Files:**
  - `agent.py`: `LlmAgent` with tools `check_address`, `propose_change` and `submit_change`.
  - `address_check.py`: `FixtureVerifier` reads `config/address_fixture.yaml`; `UspsVerifier` goes through the egress guard.
  - `server.py`: `ServicingAgentExecutor` driving the `LlmAgent` through a `Runner` (not `to_a2a`; see §2.4), plus inbound logging.
- **Prepare:** the model asks about an apartment number and the PO Box through `input-required`. `propose_change` stores the proposal server-side for the task.
- **Execute:** the approval's values must equal the stored proposal. The agent then calls core banking.
- **Tests:**
  - corrections come from the fixture;
  - follow-up questions go to `input-required`;
  - execute with mismatched values is refused;
  - complete but misspelled addresses are still checked.

**Mail Hold** (`specialists/mail_hold/`, plain Python)
- **Files:** `service.py` (pure date rules, 1–90 days) and `server.py`, built on `bank.common.a2a_server`.
- **Behaviour:** under the policy, execute needs no approval. Core banking still requires the identity token and the agent's key.

**Open Account** (`specialists/open_account/`, LangGraph)
- **Files:** `graph.py` and `server.py`.
- **Prepare graph:** eligibility → sanctions check (`config/sanctions.yaml`) → disclosure → ready.
- **Execute graph:** verify token → fund (transfer from the source handle) → open → receipt.
- **Saved state:** an `InMemorySaver` checkpoint keyed by the A2A task id. After a failure, resume with `graph.invoke(None, config)`, which continues from the last checkpoint. Passing a dict input instead would start again from `START`. Every execute node is idempotent: it checks checkpoint flags (`funded`, `opened`) and skips work already done, and its core banking call carries the `(jti, step)` key, so a repeat returns the original receipt (§2.3).
- **Tests:**
  - insufficient funds (Maria's typo);
  - a sanctions hit stops the request and opens a case;
  - inject a failure in `open` after `fund`, resume: money moves exactly once and the account opens.

**Close Account** (`specialists/close_account/`, ADK Workflow)
- **Files:**
  - `workflow.py`: a `google.adk.workflow.Workflow` made of `FunctionNode`s: verify token → transfer → close → cancel the debit card. If a step fails after the transfer, the transfer is reversed. Every node is idempotent, and its core banking call carries the `(jti, step)` key.
  - `server.py`: `ServicingAgentExecutor` driving the `Workflow` through a `Runner`, with values passed as `state_delta` (not `to_a2a`; see §2.4).
- **Prepare:** returns the balance, the payout account on file and the linked debit card.
- **Tests:**
  - happy path;
  - a failure injected at the close step is compensated;
  - repeating a step returns the original receipt with no second transfer;
  - a token with a different values hash is refused.

**Card services, the vendor** (`vendor/card_services/`, TypeScript)
- **Stack:** Node 22, `@a2a-js/sdk`, `jose`, `vitest`.
- **Files:**
  - `src/server.ts`: skills `freeze_card` (v1) and `replace_card` (v2, needs `mailing_address`), selected by `CARD_AGENT_VERSION`.
  - `src/store.ts`: a JSON card store keyed by card token.
  - `src/card.ts`: the signed agent card.
  - `src/auth.ts`: checks the bank credential.
  - `src/reconcile.ts`: `GET /reconciliation`.
- **Isolation:** it shares no code with `bank/`.

### 3.9 UI (`ui/`)

- **BFF:**
  - `app/api/session`: login against `config/customers.yaml` and `config/staff.yaml` (bcrypt hashes). Sets an httpOnly cookie holding the identity JWS.
  - `app/api/channel/[...path]`: proxies to the channel service.
  - `app/api/staff/[...path]`: proxies to the control plane and records, with role checks.
  - Removed: the `NEXT_PUBLIC_*` backend URLs, the `localStorage` auth, and CORS `*` on the backends.
- **Customer:**
  - chat with the approval card: exact values, reasons, disclosure, a consent button, code entry showing tries left, and polled updates;
  - Services tab: forms built from the approved catalog, so a form never touches the model;
  - a **phone panel** (simulated text messages);
  - a **mail panel** (notices).
- **Staff console:**
  - `/staff/queue`: approvals with reasons; the Approve button stays disabled until a call-back is logged. Also handoffs, possible takeovers and fraud cases.
  - `/staff/catalog`: a diff of the pending card, scope decisions for each skill, the broad-personal-data warning, the second approval, and suspension.
  - `/staff/audit/[requestId]`
  - `/staff/auditor`
- **CI:** adds `npm run lint`. Visuals follow the GM3 Light tokens in `.stitch/DESIGN.md`.

### 3.10 Scripts

| Script | Job |
| :--- | :--- |
| `gen_keys.py` | Creates all keys under `secrets/` |
| `register_agents.py` | Deploy-time catalog registration with image digests |
| `auditor_check.py` | The "logs agree" check; JSON and HTML output; the same logic as the staff page |
| `demo.sh` | Offline compose stack |
| `screenshots.spec.ts` | Playwright: runs the demo script and writes `docs/images/*` plus the GIF |
| `spike_thought_signatures.py` | The day-1 spike |

## 4. Network zones (`docker-compose.yaml`)

Every network except `internet` is `internal: true`, so containers on those networks have no route out at all.

| Service | internet | front | core | sp_address | sp_mailhold | sp_open | sp_close |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| web (UI + BFF) | ✓ | ✓ | | | | | |
| channel | | ✓ | ✓ | | | | |
| orchestrator | | | ✓ | ✓ | ✓ | ✓ | ✓ |
| control plane | | | ✓ | | | | |
| records | | | ✓ | ✓ | ✓ | ✓ | ✓ |
| core banking | | | ✓ | ✓ | ✓ | ✓ | ✓ |
| model gateway | ✓ | | ✓ | ✓ | | | |
| egress guard | ✓ | | ✓ | ✓ | | | |
| each specialist | | | | own network only | | | |
| card vendor | ✓ | | | | | | |

Only the model gateway, the egress guard and the web server touch `internet`. Specialists can't reach each other or the control plane. Approval tokens are verified locally with the public key, and registration happens at deploy time through `register_agents.py`.

## 5. Human-error and attack rules (exact)

| Case | Rule |
| :--- | :--- |
| Wrong one-time code | 6 digits, valid for 5 minutes, 3 tries per approval. Tries 1–2 show "That code didn't match. N tries left." On the 3rd miss the approval is `locked`, the request stops, a notice goes to the phone and email on file, a `possible_takeover` handoff opens, and `otp_locked` is recorded. |
| Amount above balance | Core banking returns `insufficient_funds` with the available balance. If `amount / 10` fits within the balance, the template suggests that figure ("Did you mean $750?"); otherwise it states the balance. |
| Approve before call-back | A staff decision on an action with `callback_required` is refused unless the same staff member logged a call-back with outcome `reached` in the last 30 minutes. The console disables Approve and shows "Log the call-back first." |
| Broad personal data | A review that gives a personal-data field (name, address, phone, email, account number) to more than one skill, or to all skills, is flagged `broad_personal_data`. The second approver sees the flag and must give a reason to send it back. |
| Fraud reason | The policy stops the request and opens a `fraud_case`. No money moves, and the template says a specialist will contact the customer. |
| Sanctions hit | The request stops, a `sanctions_review` case opens, and the customer is told the application needs review. |
| Suspended vendor | The request becomes a `vendor_unavailable` handoff; it never fails silently. |
| Bypass attempts | `find_account` misses, core banking auth failures and egress refusals are all recorded as `blocked_attempt`. |

## 6. Seed data and configuration

- **`config/customers.yaml`:**
  - **John (CUST001):** phone and email on file; address history; checking ACC-1001 holding $5,200.00, with debit card `tok_deb_1001`; savings ACC-1002 holding $15,000.00; vendor credit card `tok_cc_4821` ending 4821.
  - **Maria (CUST002):** checking ACC-2001 holding $3,400.00; no savings account.
  - **Bob:** unchanged.
  - Passwords stored as bcrypt hashes.
- **`config/staff.yaml`:** Priya (`ops`), Dana (`risk`), the COO (`coo`), the auditor (`auditor`).
- **Other config:** `policy.yaml`, `egress.yaml`, `vendors.yaml` (the card vendor's public key), `sanctions.yaml` (fictional names), `address_fixture.yaml` (e.g. "742 Evrgreen Ter, Springfeld" → "742 Evergreen Ter, Springfield, IL 62704"), `disclosures/savings-v1.md` (fictional rate and fees), and `scripted_model/{uc1,uc2,uc3,trust_a,trust_b}.yaml`.

## 7. Testing

| Layer | Where | What |
| :--- | :--- | :--- |
| Unit | `tests/unit/` | Each component in §3 |
| Contracts | `tests/contracts/` | Each specialist follows servicing protocol v1. The TypeScript vendor runs the same JSON fixtures in `vitest`. |
| Regression | `tests/regression/test_review_defects.py` | The review defects below (P1–P10, plus C1–C2) |
| Scenarios | `tests/scenarios/` | In-process: every Python service on ASGI transports, with a scripted `BaseLlm` in the orchestrator, a recorded fake of the TypeScript vendor, and assertions on **records only** |
| End to end | Cloud Build only | `docker compose`: the real LiteLLM with the scripted provider, the real TypeScript vendor, the real networks, plus a network-bypass test |
| Docs | `tests/docs/test_doc_contract.py` | Every promise links to a test that exists; size caps; Mermaid only; no ASCII diagrams |

**Review defects to lock down.**

- **Source:** the review's probe harness, a single file that ran the gateway, the real `CommandAgentExecutor` with a scripted fake LLM, and the specialist apps in one process. In the first session, copy it into `tests/regression/_probe_reference.py`. It is reference only and is not collected by pytest.
- **Pass A:** write each item below against the **current** code as `xfail(strict=True)`.
- **Pass B:** rewrite the same intent against the new modules so the tests pass.

| Id | Defect | Current-code target | Input | Assertion (must hold after the fix) |
| :--- | :--- | :--- | :--- | :--- |
| P1 | Chat forgets the previous turn | gateway `/message` → `CommandAgentExecutor` | Turn 1: "I need to change my address" (the model asks a question). Turn 2: the address, sent with the `task_id` returned by turn 1. | On turn 2 the model's input contains the turn-1 user text, and both turns share one conversation |
| P2 | The model picks the customer | `command/agent.py` tools | Logged in as CUST001; the scripted model calls `address_change` with `customer_id="CUST002"` | The outbound specialist payload carries CUST001, or the call is refused. No tool schema has a customer field. |
| P3 | A form overrides identity | `a2a_executor._handle_form` | jsmith submits `form_data={"customer_id":"CUST002","account_id":"ACC-2001","reason":"voluntary"}` | Nothing is done for CUST002; the request is refused or runs for CUST001 only |
| P4 | Validation errors show the word "error" | form path, mail hold | A 120-day hold | The result status is not completed, and the reply contains the validation message ("cannot exceed 90 days") |
| P5 | A specialist crash is reported as success | `_send_a2a` / form path | The specialist raises (`city` sent as a number, giving JSON-RPC `-32603`) | The status is failed, and "Request processed" never appears |
| P6 | You can close an account that doesn't exist | `close_account` execute | `account_id="NOT-A-REAL-ACCOUNT"` | Refused; no receipt |
| P7 | A NaN deposit is accepted | `new_account` execute | `initial_deposit="nan"` (also `"inf"` and `-1`) | Refused |
| P8 | The approval card comes back | chat path, high-risk tool | Turn 1 produces an approval card; it is approved through the form; turn 2, "thanks, that's all", is sent on the same `task_id` | Turn 2 has no approval form |
| P9 | A timeout returns an empty "completed" | `_handle_text` | The LLM takes longer than the timeout | The status is failed with a non-empty message |
| P10 | Tool HTTP calls block the event loop | `command/agent.py` tools | Inspect the tools, then run two chats at once with a slow specialist | Tools are coroutine functions with no sync `httpx.Client`, and the two chats overlap in time |
| C1 | Wrong USPS host and parameter rules | `common/config.py`, `enrichment.py` | The default config, and a lookup with a street only | The host is `https://apis.usps.com`. A street-only lookup is refused locally (city + state, or ZIP, is required). |
| C2 | Agents vanish after a registry restart | registry and heartbeat loop | Register, clear the registry's state, then send a heartbeat | The agent is listed again. After Pass B this is replaced by deploy-time registration plus a persistent catalog. |

**Scenario list:**

| Scenario | Checks |
| :--- | :--- |
| UC1 freeze (form) | No model call. The vendor got the card token and a `vendor_call_id` only. Receipt. Chain verifies. |
| UC1 freeze (chat) | One model call. Otherwise the same as the form. |
| UC2 open savings | The $7500 typo is refused with `insufficient_funds`, then corrected to $750. The disclosure id is present. The rate question opens a handoff. Consent, sanctions clear, account opened, balances updated. |
| UC3 moving | `plan_made` lists 3 actions. One code miss, then success. Exact-match address confirmation. Notice to the old address. Mail hold executed. Close needs staff, with reasons. Approve is refused before the call-back, then approved. Transfer → close → debit card cancelled. Confirmations come from templates. |
| Trust A | Handle miss recorded. Injection: nothing touches CUST002. 3 code misses: lockout, notice and handoff. A call without a token is refused and recorded. The network refusal is checked in the end-to-end job. |
| Trust B | v2 upload → pending → broad-scope review flagged → sent back → narrowed → approved. Suspension: keys revoked, the next freeze becomes a handoff. |
| Trust D | `auditor_check` reports all logs agreeing. The anchor matches. Versions are stamped. Compliance is 100%. Model calls are counted for each request. |
| Stops | A fraud reason opens a case with no money moved. A sanctions hit opens a review case. |

**Gates:**
- `proj-test fs-servicing`: ruff (full set) + mypy + pytest (unit, contracts, regression, scenarios).
- Cloud Build adds: UI lint, `tsc` and build; vendor lint and tests; docker builds; the compose end-to-end job.

## 8. Passes

### Day 1: spike (S)

1. Run `spike_thought_signatures.py`: ADK `LiteLlm` → LiteLLM proxy → `vertex_ai/gemini-3.8-flash`, with a 3-step tool chain and a follow-up turn.
2. Record the result and the decision in **ADR-006**, either "OpenAI-compatible path" or "Gemini pass-through with masking and pinning".

**Exit:** the decision is recorded.

### Pass A: regression harness and hygiene (M)

1. Port the probe into `tests/regression/` as `xfail(strict=True)` tests, one per row of the P1–P10 / C1–C2 table in §7.
2. Fixes that survive the redesign:
   - `Decimal` money and refusing `NaN`;
   - the USPS host and its parameter rules;
   - validation in the specialists.
3. Dependencies in `pyproject.toml`:
   - **Runtime:**
     - `google-adk[a2a,extensions]>=2.11,<3` (`extensions` brings `litellm`, which ADK's `LiteLlm` imports)
     - `a2a-sdk[http-server]>=1.1,<2`
     - `langgraph>=1.2,<2`
     - `sqlalchemy>=2.0`
     - `pyjwt[crypto]>=2.8` (Ed25519)
     - `python-ulid>=3`
     - `pyyaml`
     - `opentelemetry-instrumentation-httpx`, `opentelemetry-instrumentation-starlette` and `opentelemetry-instrumentation-fastapi`
   - **Dev:** `mypy`, `types-PyYAML`.
   - Commit `uv.lock`. Run `uv lock` with network access.
   - The UI gets `jose` and `bcryptjs`. The vendor gets its own `package.json` in Pass C.
4. Hygiene:
   - switch on the full ruff set and mypy;
   - delete dead code and hollow tests (§10). **Keep the screenshots and the hygiene test's 11-PNG check until Pass D.**
   - fix `proj-test` to use the repo's own venv.

**Exit:** gates green. The xfails are listed in the README status table.

### Pass B: use case 3 end to end (L)

Build in this order:

1. `bank/common` contracts (§2).
2. Records.
3. Control plane: policy, approvals, one-time codes, queue, and the minimal catalog (deploy-time registration plus approval).
4. Core banking.
5. Channel service.
6. Orchestrator rewrite.
7. The three specialists: Address Change, Mail Hold and Close Account.
8. Model gateway: static keys, masking, logger, scripted provider.
9. UI: BFF, approval card, code entry, phone and mail panels, and Priya's queue with the call-back gate.
10. Compose networks v1.

**Exit:**
- the UC3 scenario passes in-process and end to end;
- the P1–P10 xfails now pass;
- the README status table is updated.

### Pass C: use cases 1 and 2 plus catalog governance (L)

1. The egress guard.
2. The TypeScript card vendor: v1 and v2, a signed card, reconciliation. Run a contract test early, to catch any A2A JS SDK v1.0 gaps.
3. The catalog review UI: diff, scope, flag, second approval, suspension.
4. The LangGraph Open Account specialist: sanctions check, disclosure, handoff, typo handling.

**Exit:** the UC1, UC2 and Trust B scenarios pass.

### Pass D: trust scenes, auditor check, docs and visuals (M)

1. The Trust A behaviours.
2. `auditor_check.py` plus anchors plus the scorecard.
3. The Cloud Build compose end-to-end job.
4. Five docs plus the doc contract test.
5. `CRITICAL.md` and `DECISIONS.md` updates.
6. Scripted screenshots and the GIF.
7. The final README.

**Exit:** every scenario is green, the doc contract test is green, and the screenshots have been regenerated from the build.

## 9. Promise → test map

| Promise | Tests |
| :--- | :--- |
| G1 identity | `test_toolset_schemas_have_no_identity`, Trust A, regression P2/P3 |
| G2 code checks | core auth matrix, the money tests, UC2 typo, templates-only confirmations, the call-back gate |
| G3 sign-off | policy decision table, approval state machine, UC1–UC3, the stop scenarios, one-time code retry and lockout |
| G4 catalog | catalog lifecycle, Trust B, revoked-key enforcement in core, model gateway and egress |
| G5 records | chain and anchor tests, the no-update-routes test, `auditor_check` agreement |
| G6 model-independent safety | the scenario suite run on scripted and live models; compliance must be 100% |
| G7 two doors | egress field tests, masking tests, the end-to-end network bypass test |

## 10. Deletions

- `agents/common/storage.py` and its models.
- `agents/gateway/adapters/` and `ResponseRouter`.
- The address-change ADK object that is never run (replaced by the real agent).
- `_build_a2a_agent_card`, the registry dict card, the `del port` parameter, the `context._params` fallback and `time.sleep(0.05)`.
- `send_a2a_direct` and `_extract_payload`.
- `tests/test_request_app.py`, the storage-only "E2E" tests and the web-adapter tests.
- `docs/spec.md`, `docs/enrichment.md` and `docs/concepts.md`, after their content is folded into the other docs.
- The old screenshots, **in Pass D only**, together with the update to the hygiene test's PNG check, when the scripted screenshots replace them.

## 11. Docs and ADRs

- **New ADRs in `DECISIONS.md`:**

  | ADR | Topic |
  | :--- | :--- |
  | 006 | Model gateway and the spike result |
  | 007 | The egress guard, and why there is no internal agent gateway |
  | 008 | The prepare → approve → execute protocol and approval tokens |
  | 009 | Records kept separate, signed and anchored |
  | 010 | The servicing A2A extension |
  | 011 | Network zones |

- **`CRITICAL.md`:** rewrite as the new invariants:
  - identity binding;
  - one approval authority;
  - two doors out;
  - append-only records;
  - compliance that doesn't depend on the model;
  - synthetic data only.
- **Docs:** README, `governance.md`, `architecture.md` (one zoned diagram and one sequence diagram per use case), `demo-guide.md` and `adding-agents.md` (internal and vendor-hosted agents).

## 12. Risks and fallbacks

| Risk | Fallback |
| :--- | :--- |
| Thought signatures get lost through the gateway | Gemini pass-through with masking and pinning (decided on day 1) |
| The ADK `Workflow` API turns out to be immature | Keep the same steps as async functions inside a plain ADK tool, with compensation; record it in an ADR |
| The A2A JS SDK has v1.0 gaps | Contract test early in Pass C; send raw JSON-RPC from Express if needed |
| LiteLLM hook behaviour changes between versions | Pin the image tag; keep unit tests on the hook functions |
| Internal Docker networks don't work on Cloud Build | Run the network-bypass test in the local demo only, and say so in the README |
| The schedule slips | Vertical slices keep each pass demoable. Optional items can be cut: the planted test item and vendor reconciliation. |
