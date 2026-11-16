# System Architecture

Springfield Savings runs 15 runtime services across isolated network zones. Internal Python specialists (`Google ADK`, `LangGraph`, and plain Python) and an external TypeScript card processor (`@a2a-js/sdk`) communicate over **A2A Protocol v1.0** (`SendMessage` JSON-RPC) using one three-phase servicing contract (`prepare -> approve -> execute`).

---

## 1. Zoned Network & Component Topology

Every Docker network in [`docker-compose.yaml`](../docker-compose.yaml) except `internet` is configured with `internal: true`. Specialists cannot reach the internet, the control plane, or each other; outbound traffic exits solely through `model-gateway` (`:4000`) and `egress` (`:8030`).

```mermaid
flowchart TB
    subgraph INTERNET["Internet Zone (External)"]
        BROWSER["Customer & Staff Browsers"]
        VENDOR["Card Services Agent (TypeScript :8401)"]
        PHONE["Mobile Phone Simulator (SMS :8402)"]
        USPS["USPS Addresses v3 API"]
        LLM["Gemini Platform (gemini-3.8-flash) or Scripted Model"]
    end

    subgraph FRONT["Bank Front Zone (internal: true)"]
        UI["Web UI & Session Server (:3000)"]
    end

    subgraph COREZONE["Bank Core Zone (internal: true)"]
        CHAN["Channel Service (:8300)"]
        ORCH["Orchestrator Agent (:8100)"]
        CP["Control Plane: Catalog, Policy & OTP (:8000)"]
        REC[("Records: Signed Audit Trail (:8010)")]
        AW["Anchor Writer: Daily Checkpoints"]
        CORE[("Core Banking: Accounts & Token Check (:8020)")]
        MGW["Model Gateway: LiteLLM & Masking (:4000)"]
        EG["Egress Guard: Allowlist & Scope Check (:8030)"]
    end

    subgraph SP_ZONES["Specialist Networks (1 internal: true network each)"]
        SP_ADDR["Address Change Agent (:8201)"]
        SP_HOLD["Mail Hold Agent (:8202)"]
        SP_OPEN["Open Account Agent (:8203)"]
        SP_CLOSE["Close Account Agent (:8204)"]
    end

    BROWSER -->|"HTTPS & Session Cookie"| UI
    BROWSER -->|"Device PIN Login"| PHONE
    UI -->|"Signed Identity Token"| CHAN
    UI -->|"Staff Operations & Catalog"| CP
    UI -->|"Audit Read"| REC
    CHAN -->|"A2A v1.0"| ORCH
    CHAN -->|"Consent & One-Time Code"| CP

    ORCH -->|"Catalog, Policy & Tokens"| CP
    ORCH -->|"Account Handles"| CORE
    ORCH -->|"A2A Prepare & Execute"| SP_ADDR & SP_HOLD & SP_OPEN & SP_CLOSE
    ORCH -->|"A2A (Card Token Only)"| EG
    ORCH -->|"Model Calls"| MGW

    CP -->|"Out-of-Band OTP SMS"| EG
    EG -->|"Deliver SMS"| PHONE

    SP_ADDR -->|"Model Calls"| MGW
    SP_ADDR -->|"USPS Lookup"| EG
    SP_ADDR & SP_HOLD & SP_OPEN & SP_CLOSE -->|"Signed Approval Token"| CORE
    SP_ADDR & SP_HOLD & SP_OPEN & SP_CLOSE -.->|"Inbound Call Log"| REC

    MGW -->|"Masked Prompts"| LLM
    EG -->|"Opaque Call ID & Vendor Key"| VENDOR
    EG -->|"City/State or ZIP"| USPS

    CP & CORE & ORCH -.->|"Signed Audit Events"| REC
    MGW -.->|"Model Call Log"| REC
    EG -.->|"Outside Call Log"| REC
    AW -.->|"Sign Head -> anchors.log"| REC

    classDef gcpBlue fill:#E8F0FE,stroke:#1A73E8,color:#174EA6,stroke-width:1.5px;
    classDef gcpGreen fill:#E6F4EA,stroke:#1E8E3E,color:#0D652D,stroke-width:1.5px;
    classDef gcpYellow fill:#FEF7E0,stroke:#F9AB00,color:#B06000,stroke-width:1.5px;
    classDef gcpGrey fill:#F8F9FA,stroke:#5F6368,color:#202124,stroke-width:1.5px;

    class BROWSER,VENDOR,PHONE,USPS,LLM gcpGrey;
    class UI,CHAN,ORCH gcpBlue;
    class CP,REC,AW,CORE,MGW,EG gcpYellow;
    class SP_ADDR,SP_HOLD,SP_OPEN,SP_CLOSE gcpGreen;
```

### Service & Network Matrix

| Service | Port | Stack | Attached Networks | Mounted Secret Material |
| :--- | :--- | :--- | :--- | :--- |
| `ui` | `3000` | Next.js 16 + React 19 + `jose` | `internet`, `front` | `web_identity.ed25519` (`.pub`) |
| `channel` | `8300` | FastAPI + `a2a-sdk` client | `front`, `core` | `services/channel.yaml`, `web_identity.ed25519.pub` |
| `orchestrator` | `8100` | Google ADK (`LlmAgent`) | `core`, `sp_address`, `sp_mailhold`, `sp_open`, `sp_close` | `services/orchestrator.yaml`, `web_identity.ed25519.pub`, `control_plane_approval.ed25519.pub`, `card_vendor.ed25519.pub` |
| `control-plane` | `8000` | FastAPI + SQLAlchemy Core | `core` | `control_plane_approval.ed25519` (`.pub`), `web_identity.ed25519.pub`, `card_vendor.ed25519.pub`, `deployer.ed25519.pub`, `otp_hmac.key`, key manifests |
| `records` | `8010` | FastAPI + SQLAlchemy Core | `core`, `sp_address`, `sp_mailhold`, `sp_open`, `sp_close` | `records_signing.ed25519` (`.pub`), `anchor_writer.ed25519.pub`, `web_identity.ed25519.pub`, `customer_hmac.key`, `service_keys.yaml`, `agent_keys.yaml`, `data/anchors:ro` |
| `anchor-writer` | — | Python daemon (`scripts.anchor_writer`) | `core` | `anchor_writer.ed25519` (`.pub`), `records_signing.ed25519.pub`, `services/anchor_writer.yaml`, `data/anchors` |
| `core` | `8020` | FastAPI + SQLAlchemy Core | `core`, `sp_address`, `sp_mailhold`, `sp_open`, `sp_close` | `services/core.yaml`, `agent_keys.yaml`, `web_identity.ed25519.pub`, `control_plane_approval.ed25519.pub` |
| `model-gateway` | `4000` | LiteLLM Proxy (`CustomLLM`) | `internet`, `core`, `sp_address` | `model_keys.yaml`, `services/model_gateway.yaml` |
| `egress` | `8030` | FastAPI + `httpx` | `internet`, `core`, `sp_address` | `egress_keys.yaml`, `services/egress.yaml`, `.ed25519.pub` keys |
| `address-change` | `8201` | Google ADK (`LlmAgent`) | `sp_address` | `services/address_change.yaml`, `.ed25519.pub` keys |
| `mail-hold` | `8202` | Plain Python (`ServicingAgentExecutor`) | `sp_mailhold` | `services/mail_hold.yaml`, `.ed25519.pub` keys |
| `open-account` | `8203` | LangGraph (`StateGraph` + `InMemorySaver`) | `sp_open` | `services/open_account.yaml`, `.ed25519.pub` keys |
| `close-account` | `8204` | Google ADK (`Workflow` + `FunctionNode`) | `sp_close` | `services/close_account.yaml`, `.ed25519.pub` keys |
| `card-vendor` | `8401` | Node 22 + TypeScript (`@a2a-js/sdk`) | `internet` | `card_vendor.ed25519` (`.pub`), `services/card_vendor.yaml` |
| `phone-simulator` | `8402` | FastAPI out-of-band SMS simulator | `internet` | `services/phone_simulator.yaml` |

---

## 2. Servicing Protocol v1 (`prepare -> approve -> execute`)

Every specialist invocation sends a `ServicingPayload` (`mode`, `skill`, `values`) inside an A2A `DataPart`, accompanied by request-level A2A metadata (`SendMessageRequest.metadata`: `fs.identity`, `fs.approval`, `fs.request_id`, `fs.conversation_id`), and returns a structured `ServiceResult` (`DataPart`) inside A2A task artifacts:

1. **`prepare` (`payload.mode = "prepare"`):** Validates parameters, enriches data (`FixtureVerifier` / `UspsVerifier`), runs pre-checks (eligibility, sanctions, balances), and returns either:
   - `status = "input_required"` (`TASK_STATE_INPUT_REQUIRED`) with a clarifying question;
   - `status = "ready"` with canonical `values`, `facts` (used by `policy.yaml`), `display`, and optional `disclosure_id`; or
   - `status = "refused"` with structured error codes (`insufficient_funds`, `sanctions_hit`, `past_start_date`, `hold_exceeds_max_days`).
2. **`approve` (`bank.control_plane`):** Evaluates `config/policy.yaml` over `(action, values, facts)`. Once required steps (`consent`, `otp`, `staff`) complete, `control_plane` mints a single-use Ed25519 JWS token (`x-fs-approval` / `fs.approval`) with `vals = sha256_canonical(values)`.
3. **`execute` (`payload.mode = "execute"`, `fs.approval = <jws>`):** Specialist and `bank.core` verify the JWS locally (`control_plane_approval.ed25519.pub`) and apply mutations idempotently under `(jti, step)` (`x-fs-idempotency-step`). Confirmation text is rendered by `bank/orchestrator/templates.py` from the returned receipt.

---

## 3. Use Case Sequence Diagrams

### 3.1 Use Case 1 — Simple Card Freeze (Form `0` Model Calls vs. Chat `1` Model Call)

```mermaid
sequenceDiagram
    autonumber
    actor C as John (jsmith)
    participant UI as Next.js UI + BFF
    participant CH as Channel (:8300)
    participant OR as Orchestrator (:8100)
    participant MG as Model Gateway (:4000)
    participant CP as Control Plane (:8000)
    participant EG as Egress Guard (:8030)
    participant CV as Card Vendor TS (:8401)
    participant RC as Records (:8010)

    C->>UI: Submit Freeze Card (Form or Chat)
    UI->>CH: POST /conversations/{id}/messages (x-fs-identity JWS)
    CH->>OR: A2A SendMessage (fs.identity)
    opt Chat mode only (Form mode makes 0 model calls)
        OR->>MG: POST /v1/chat/completions (credit card ending 4821)
        MG-->>RC: POST /model-calls (masked prompt)
        MG-->>OR: tool_call freeze_card(card="credit card ending 4821")
    end
    OR->>CP: Check catalog (card_services == approved) & policy (none)
    OR->>EG: POST /vendor/card_services/a2a (skill=freeze_card, card_token=tok_cc_4821)
    Note over EG: Strip fs.* metadata & verify approved_scopes<br/>Assign opaque vcall_<ulid> + vendor key
    EG->>CV: A2A SendMessage (card_token, vcall_<ulid>)
    CV-->>EG: ServiceResult(status="completed", frozen)
    EG-->>RC: POST /outside-calls (field_names=["card_token"])
    EG-->>OR: Completed receipt
    OR-->>RC: POST /events (receipt, signed & chained)
    OR-->>CH: Deterministic freeze confirmation ("Credit card ending 4821")
    CH-->>UI: Status completed + receipt
```

### 3.2 Use Case 2 — Multi-Turn Open Savings Account (`$7500` Typo, Disclosure & Handoff)

```mermaid
sequenceDiagram
    autonumber
    actor M as Maria (mjones)
    participant CH as Channel (:8300)
    participant OR as Orchestrator (:8100)
    participant MG as Model Gateway (:4000)
    participant OA as Open Account LangGraph (:8203)
    participant CB as Core Banking (:8020)
    participant CP as Control Plane (:8000)
    participant RC as Records (:8010)

    M->>CH: "Open a savings account with $7500"
    CH->>OR: A2A SendMessage (Turn 1)
    OR->>MG: /v1/chat/completions
    MG-->>OR: open_account(savings, 7500, checking_2001)
    OR->>OA: A2A prepare (amount=7500, ACC-2001)
    OA->>CB: GET /customers/CUST002/facts (balance=$3,400.00)
    OA-->>OR: ServiceResult(status="refused", code="insufficient_funds", available="3400.00")
    OR-->>M: "Available balance is $3,400.00. Did you mean $750.00?"

    M->>CH: "Yes, $750 instead"
    CH->>OR: A2A SendMessage (Turn 2, same conversation)
    OR->>MG: /v1/chat/completions (with Turn 1 context)
    MG-->>OR: open_account(savings, 750, checking_2001)
    OR->>OA: A2A prepare (eligibility -> sanctions -> disclosure)
    OA-->>OR: ServiceResult(status="ready", disclosure="savings-v1")
    OR->>CP: Create approval (required=["consent"])
    OR-->>M: Approval card + full savings-v1 rate & fee disclosure

    M->>CH: "Wait, is this the best rate you have?"
    CH->>OR: A2A SendMessage (Turn 3)
    OR->>CP: Open handoff (tag="handoff" -> Priya's Queue)
    OR-->>M: Handoff opened; pending savings approval card stays active below

    M->>CH: POST /consent (approve)
    CH->>CP: Record consent & issue Ed25519 approval token (jti)
    CH->>OR: Resume execute with fs.approval
    OR->>OA: A2A execute (verify_token -> fund -> open -> receipt)
    OA->>CB: Transfer $750 (step="fund") + Open ACC-2002 (step="open")
    CB-->>RC: Signed audit events + core receipts
    OR-->>M: Deterministic new-account receipt (savings ending 2002, $750.00)
```

### 3.3 Use Case 3 — Compound House Move (`plan_order`, OTP Retry & Call-Back Gate)

```mermaid
sequenceDiagram
    autonumber
    actor J as John (jsmith)
    actor P as Priya (ops)
    participant CH as Channel (:8300)
    participant OR as Orchestrator (:8100)
    participant AD as Address Change ADK (:8201)
    participant MH as Mail Hold Python (:8202)
    participant CL as Close Account Workflow (:8204)
    participant CP as Control Plane (:8000)
    participant PH as Phone Simulator (:8402)
    participant CB as Core Banking (:8020)
    participant RC as Records (:8010)

    J->>CH: "Moving to 742 Evrgreen Ter... hold mail... close checking"
    CH->>OR: A2A SendMessage
    Note over OR: Queue plan_order:<br/>1. address_change -> 2. mail_hold -> 3. close_account
    OR->>AD: A2A prepare ("742 Evrgreen Ter, Springfeld")
    AD-->>OR: Follow-up: apartment? replace PO Box?
    J->>CH: "No apartment, keep the PO Box"
    CH->>OR: Forward reply
    OR->>AD: A2A prepare -> ready ("742 Evergreen Ter, Springfield, IL 62704")
    OR->>CP: Create approval (consent + otp) -> deliver SMS via egress
    CP->>PH: Out-of-band SMS OTP to 555-0101
    J->>CH: Consent -> 1 wrong code ("2 tries left") -> valid OTP from phone
    CP-->>OR: Approval token #1 (starts 10-min OTP reuse window)
    OR->>AD: A2A execute -> CB updates address + queues letter to old address
    AD->>CB: POST /customers/CUST001/address (step="address_change")

    OR->>MH: A2A prepare & execute (policy="none", future relative dates)
    MH->>CB: POST /customers/CUST001/mail-holds

    OR->>CL: A2A prepare (ACC-1001 balance=$5,200, payout=ACC-1002)
    OR->>CP: Create approval (balance >= $1,000 + address changed today -> consent + otp + staff)
    J->>CH: Consent (OTP satisfied automatically by 10-min window)
    P->>CP: Early Approve -> 409 ("Log the call-back first.") -> Log call-back (reached) + Approve
    CP-->>OR: Approval token #2
    OR->>CL: A2A execute (verify_token -> transfer -> close -> cancel_debit_card)
    CL->>CB: Transfer $5,200 -> Close ACC-1001 -> Cancel tok_deb_1001
    CB-->>RC: Receipts & hash-chained events
    CH-->>J: Polled update: deterministic closure & transfer receipt
```

---

## 4. Real vs. Simulated & Google Cloud Mapping

| Real in This Repository | Simulated for Self-Contained Execution |
| :--- | :--- |
| A2A Protocol v1.0 (`SendMessage`) across all internal and external agents; deployer-signed catalog baseline, four-eyes review, scope diffs, and emergency suspension; declarative policy engine and single-use Ed25519 approval tokens (`x-fs-approval`); separate Ed25519-signed `records` service and `anchor-writer`; both outbound doors (`model-gateway` + `egress`) with masking, scope enforcement, and call logs; `internal: true` Docker network zones; identity and `(jti, step)` checks at Core Banking; Google ADK, LangGraph, Python, and TypeScript agents; full scenario suite and `auditor_check.py` | Springfield Savings itself (fictional 1-branch bank); public internet and carrier SMS network (`vendor/phone_simulator` on `:8402` and `vendor/card_services` on `:8401`); Core Banking ledger (SQLite/PostgreSQL via `StorageBackend`); postal/email letters (recorded in `records.notices`); sanctions list (`config/sanctions.yaml`) and USPS offline fixture (`config/address_fixture.yaml`); write-once daily anchors (`data/anchors/anchors.log`); static shared-secret caller keys and demo passwords (no hardware MFA) |

| This Showcase Component | Google Cloud Production Equivalent |
| :--- | :--- |
| **Model Gateway (`model_gateway/`)** | **Agent Gateway** + **Model Armor** |
| **Egress Guard (`bank/egress/`)** | **Agent Gateway** egress or **Secure Web Proxy** |
| **Agent Catalog (`bank/control_plane/catalog.py`)** | **Agent Registry** |
| **Static Service & Agent Keys (`secrets/`)** | **Agent Identity** / GKE Workload Identity / mTLS |
| **Ed25519 Signing Keys (`*.ed25519`)** | **Cloud KMS** asymmetric signing keys |
| **Daily Chain Anchor (`anchors.log`)** | **Cloud Storage** with **Bucket Lock** (write-once retention) |

## 5. Storage, Persistence & Observability

- **Dialect-Agnostic Storage (`bank/common/store.py`):** Every stateful service (`records`, `control_plane`, `core`, `channel`) uses a `StorageBackend` `Protocol` implemented by `InMemoryBackend` and `SqlBackend` on **SQLAlchemy 2.0 Core** (`Table`, `select`, `insert`, `update`, `delete` over async connection pools, zero ORM `relationship()` magic). Every unit and scenario test runs parameterized across both `memory` and file-backed `sqlite`.
- **Correlation & Telemetry:** One `request_id` (`req_<ulid>`) and `conversation_id` (`conv_<ulid>`) tie together channel turns, ADK/LangGraph executions, model calls (`x-litellm-spend-logs-metadata`), core banking receipts (`x-fs-request-id`), and audit events. External calls substitute `vcall_<ulid>` at `bank.egress` so internal IDs never cross the boundary. OpenTelemetry (`OTEL_EXPORTER=none|console|otlp`) defaults to `none` for zero-credential offline execution.
