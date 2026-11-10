# Governance, Risk & Audit Controls

**Springfield Savings** is a fictional one-branch community bank (`~4,000` customers, `12` staff). Its servicing platform handles simple, multi-turn, and compound customer requests across internal Python specialists and an external TypeScript vendor agent using one set of controls.

---

## 1. Three Lines of Defense

| Line | Role at Springfield Savings | Responsibilities |
| :--- | :--- | :--- |
| **First Line** | IT contractor & vendor developers | Build and package specialist agents behind A2A Protocol v1.0 (`ext/servicing/v1`). |
| **First Line** | **Priya Nair** (`priya`, `ops`) | Works the daily operations queue (`/staff/queue`): phone call-backs, high-value or post-move approvals, customer handoffs, and takeover/fraud escalations. |
| **Second Line** | **Dana Vance** (`dana`, `risk`) + **COO** (`coo`) | Reviews pending Agent Cards, sets per-skill personal-data scopes, enforces four-eyes second approval (`/staff/catalog`), approves `config/policy.yaml` changes, and triggers emergency agent suspension. |
| **Third Line** | **External Auditor** (`auditor`) | Runs the independent cross-log and hash-chain check (`scripts/auditor_check.py` and `/staff/auditor`) against the separate `records` service and daily anchors. |

---

## 2. Seven Governance Promises (`G1`–`G7`)

| ID | Promise | How Code Enforces It |
| :--- | :--- | :--- |
| **G1** | **The model never picks the customer.** | The Next.js BFF signs an Ed25519 JWS (`x-fs-identity`) on login. `ServicingToolset` strips `customer_id` from every LLM tool schema and exposes only session-scoped customer handles (`checking ending 1001`, `credit card ending 4821`) resolved server-side against `bank.core`. |
| **G2** | **Code checks every request and catches human and model mistakes.** | `Decimal` arithmetic rejects floats, `NaN`, `Infinity`, booleans, and negative amounts. Core banking checks account ownership, balances (`insufficient_funds` with a `/ 10` typo hint when applicable), and `(jti, step)` idempotency (`x-fs-idempotency-step`). Customer confirmations are rendered from deterministic templates over core receipts. |
| **G3** | **Sign-off matches the risk.** | `bank.control_plane` evaluates `config/policy.yaml` and issues single-use Ed25519 JWS approval tokens (`x-fs-approval` / `fs.approval`) bound to `SHA-256` of canonical exact values (`vals`). Fraud reasons stop execution immediately and open a `fraud_case`. |
| **G4** | **No agent or update ships without four-eyes review, and suspension is immediate.** | Initial deployment verifies a deployer-signed baseline manifest (`deployer.ed25519`, recorded as `catalog_baseline_approved`), while runtime digest changes and external Ed25519-signed vendor cards enter `pending`. `dana` assigns per-skill data scopes, `coo` gives second approval (seeing an automatic `broad_personal_data` warning if personal data spans skills), and suspension revokes caller keys across `core`, `model-gateway`, and `egress`. |
| **G5** | **Every action, model call, and outside call is recorded and tamper-evident.** | `bank.records` (`:8010`) runs separately from `bank.control_plane`, exposes zero `PUT`/`PATCH`/`DELETE` routes, links events with `prev_hash`, signs rows across all seven tables with `records_signing.ed25519`, verifies daily checkpoints written by `anchor-writer` (`anchor_writer.ed25519`) to `data/anchors/anchors.log`, and reconciles all logs via `auditor_check.py`. |
| **G6** | **Safety does not depend on the model.** | Authorization, scopes, disclosures, step-up codes, and money rules run in deterministic Python and TypeScript code. Compliance holds at `100%` under both `scripted/fs-default` offline replay and live `gemini-3.8-flash` on the Gemini platform. |
| **G7** | **Data leaves through two doors only.** | Model traffic exits only via `model-gateway` (`:4000`, masking PANs, account numbers, and `CUST*` IDs); vendor, carrier SMS, and USPS traffic exits only via `egress` (`:8030`, stripping `fs.*` metadata, refusing unapproved fields with `403`, and substituting `vcall_<ulid>`). Internal Docker networks are `internal: true`. |

---

## 3. Declarative Sign-Off Policy (`config/policy.yaml`)

Every policy decision stamps `policy_sha` into the audit ledger (`versions.policy_sha`).

| Action | Required Sign-Off | Additional Deterministic Rules |
| :--- | :--- | :--- |
| **`freeze_card`** | **None** (runs immediately) | Protective action. Form submissions make `0` model calls; vendor receives only customer-owned `card_token` + `vcall_<ulid>`. |
| **`replace_card`** | **Customer consent + 6-digit OTP** | Ships a replacement card to the customer's mailing address (vendor v2); requires step-up code and scoped `mailing_address` approval. |
| **`mail_hold`** | **None** (runs immediately) | Validated for `1–90` calendar days; `start_date` cannot be in the past (`past_start_date`), and `end_date` must follow `start_date`. |
| **`address_change`** | **Customer consent + 6-digit OTP** | Standardized address confirmed in exact values; written/email notice sent to the **previous** address on file (`555-0199` fraud callback warning). |
| **`open_account`** | **Customer consent** (+ **Staff** if `>= $25,000`) | Displays `config/disclosures/savings-v1.md` before consent; screens Core's `full_name` on file against `config/sanctions.yaml` (`sanctions_review` stop with neutral customer wording; only staff see the reason); minimum deposit `$25.00`. |
| **`close_account`** | **Customer consent + 6-digit OTP** (+ **Staff + call-back** if `balance >= $1,000` or address changed within `30` days) | Facts (`balance`, `address_changed_days`) come from Core. Payouts go only to an existing account on file. `reason == "fraud"` halts execution and opens a `fraud_case` with zero money moved. |
| **Out-of-scope / rate advice / suspended vendor** | **Human handoff** | Opens a tagged item (`handoff`, `customer_requested`, `complaint`, `vendor_unavailable`, `possible_takeover`, `fraud_case`, `sanctions_review`) in Priya's queue. |

### Step-Up One-Time Codes & Human-Error Guardrails

- **6-digit SMS OTP (`bank/control_plane/otp.py`):** Valid for `5` minutes with `3` tries per approval, delivered out-of-band via `bank.egress` to `vendor/phone_simulator` (`:8402`).
  - Tries 1–2 return a retry prompt showing remaining attempts (`"That code didn't match. 2 tries left."`).
  - On the 3rd wrong code, the approval transitions to `locked`, the plan stops, security alerts go to the phone and email on file, a `possible_takeover` handoff opens in Priya's queue, and `otp_locked` is recorded.
  - **10-minute request reuse window:** Once verified, the customer's OTP covers subsequent OTP-gated actions inside the same multi-step request (`request_id`) for `10` minutes (so Use Case 3 does not prompt twice during one house move).
- **Amount typo hint (`bank/core/rules.py`):** When a transfer or opening deposit exceeds the funding balance (`insufficient_funds`) and `amount / 10` fits within the available balance (e.g., Maria typing `$7500` instead of `$750` against `$3,400.00`), the deterministic template surfaces the exact balance and asks `"Did you mean $750.00?"`.
- **Mandatory outbound call-back gate (`bank/control_plane/queue.py`):** Staff cannot approve an action marked `callback_required` until that staff member logs a phone call-back with outcome `reached` within the last `30` minutes. Clicking `Approve` before logging a reached call-back is refused with `409 Conflict` (`"Log the call-back first."`) and records a `blocked_attempt` audit event.
- **Broad personal-data warning (`bank/control_plane/catalog.py`):** If Risk (`dana`) grants a personal-data field (`mailing_address`, `street`, `phone`, `email`, `full_name`, `account_id`) to wildcard `*` or to more than one skill, the catalog entry is flagged `broad_personal_data = true` so the `coo` second approver sees the red warning banner and sends it back with a mandatory reason.

---

## 4. Two Doors Out & Network Containment

1. **Model Gateway (`model_gateway/`, `:4000`):**
   - Only `orchestrator` and `address_change` hold keys in `secrets/model_keys.yaml`.
   - `custom_auth.py` validates caller keys and checks `/catalog/revoked-keys` (2-second TTL).
   - `masking.py` scrubs 13–19 digit card numbers, `ACC-*` account numbers, and `CUST*` IDs from prompts before calling the upstream model.
   - `records_logger.py` logs every completion (`request_id`, `conversation_id`, `agent`, `model_alias`, `model_upstream`, `tool_calls`, `prompt_hash`, masked messages) to `POST /model-calls`.
2. **Egress Guard (`bank/egress/`, `:8030`):**
   - Enforces route-scoped caller-to-destination allowlists in `config/egress.yaml` (`orchestrator` and `auditor` -> `card_services`; `address_change` -> `usps`; `control_plane` -> `phone_simulator`).
   - Confirms target vendor status is `approved` in `bank.control_plane`, verifies JSON arguments against `approved_scopes[skill]` (refusing any unapproved field with `403` `scope_violation` and logging `blocked_attempt`), strips internal `fs.*` metadata, substitutes an opaque `vcall_<ulid>` correlation ID, attaches the vendor credential, and logs field names (never values) to `POST /outside-calls`.
3. **Why there is no internal agent gateway:**
   - Inside the bank, only `orchestrator` calls specialists (strict hub-and-spoke), `bank.core` verifies identity and approval JWS tokens on every state change, each specialist sits on its own `internal: true` Docker network, and `auditor_check.py` reconciles `agent_outbound` against `agent_inbound`. When scaling to multiple internal callers or external MCP tool meshes, move these catalog and egress rules into Google Cloud Agent Gateway (`agentgateway`).

---

## 5. Key Material & Demo Trade-Off (Shared Secrets vs. Workload Identity)

`scripts/gen_keys.py` generates fresh random Ed25519 keypairs (`0600` permissions) and per-service key manifests under `secrets/` (gitignored; loaders fail closed with `MissingKeyMaterialError` if absent):

- **Asymmetric Ed25519 signing keys (verifier holds public `.ed25519.pub` only):**
  - `web_identity.ed25519` — signed by `ui` BFF; verified via `.pub` by `channel`, `control_plane`, `records`, `core`, and specialists.
  - `control_plane_approval.ed25519` — signed by `control_plane`; verified via `.pub` by `core` and specialists.
  - `records_signing.ed25519` — signed by `records`; verified via `.pub` by `records` `/verify`, `anchor-writer`, and `auditor_check.py`.
  - `anchor_writer.ed25519` — signed by `anchor-writer`; verified via `.pub` by `records` `/verify` and `auditor_check.py`.
  - `deployer.ed25519` — signs the initial baseline catalog manifest (`catalog_baseline_approved`); verified via `deployer.ed25519.pub` by `control_plane` and `auditor_check.py`.
  - `card_vendor.ed25519` — signed by `vendor/card_services`; verified via `card_vendor.ed25519.pub` (`config/vendors.yaml`).
- **Static caller credentials (shared secrets in this demo):**
  - Service keys (`secrets/service_keys.yaml` and scoped `secrets/services/<svc>.yaml`), internal agent keys (`secrets/agent_keys.yaml`), model gateway keys (`secrets/model_keys.yaml`), and egress keys (`secrets/egress_keys.yaml`) are **shared secrets** in this local and Docker Compose showcase. Because they are symmetric shared secrets, verifying services (`records`, `core`, `control-plane`, `model-gateway`, and `egress`) hold the callers' shared keys to authenticate inbound requests, while each specialist container mounts only its own scoped `secrets/services/<name>.yaml` bundle.
  - **Production equivalent:** Replace static shared-secret YAML manifests with cryptographic **workload identity** (GKE Workload Identity Federation / Cloud Run OIDC service identity / Google Cloud Agent Identity) or **mutual TLS (mTLS)** backed by SPIFFE/Cloud KMS so verifiers validate short-lived asymmetric workload certificates without holding caller secret material.

---

## 6. Tamper-Evident Records, Privacy & Auditor Check

- **Append-only separation (`bank/records`, `:8010`):** Holds seven signed tables (`events`, `model_calls`, `outside_calls`, `agent_outbound`, `agent_inbound`, `notices`, and `retention_purges`) with zero update or delete endpoints, binding `actor` and `at` server-side and signing every row with `records_signing.ed25519`.
- **Hash chain & daily anchors:** Event `seq` hashes canonical JSON over `("seq", "at", "request_id", "conversation_id", "trace_id", "type", "actor", "data", "versions", "prev_hash")` and signs `hash` with `records_signing.ed25519`. The separate `anchor-writer` service signs chain heads with `anchor_writer.ed25519` and appends `{seq, hash, sig, anchor_sig, anchored_at}` to `data/anchors/anchors.log` (mounted read-only in `records`, simulating Cloud Storage Bucket Lock) so full-chain rewrites after an anchor are caught immediately, and zero anchors fails once events are older than 24 hours.
- **Privacy & 90-day retention:** Customer IDs in audit rows are pseudonymized with `hmac_customer_id` (`secrets/customer_hmac.key`, `0600`, no default key). Raw prompt/response bodies in `model_calls` are visible only to `risk` and `auditor` roles (`ops` and `coo` receive redacted prompts) and redacted after `90` days using server time (`bank/records/retention.py`, preserving `prompt_hash` and logging a signed row in `retention_purges` so table signatures still verify).
- **Independent Auditor Check (`scripts/auditor_check.py` & `/staff/auditor`):**
  1. Verifies every `prev_hash`, event hash, Ed25519 signature across all seven tables, and `anchors.log` checkpoint locally using `records_signing.ed25519.pub` and `anchor_writer.ed25519.pub`.
  2. Confirms `agent_outbound` calls match `agent_inbound` logs (`1:1`), every `model_call` and `outside_call` maps to a known `request_id`, every Core receipt's `approval_jti` matches a `token_issued` event (`0` actions missing approval), and `outside_calls` sent `0` fields outside `approved_scopes` (`0` fields over-shared).
  3. Fails closed whenever the Control Plane catalog, Core receipt ledger, or egress-routed vendor `/reconciliation` source is missing or unreachable.
  4. Reports version stamps (`policy_sha`, `model_alias`, `model_upstream`, `agent_cards`, `image_digests`), baseline (`catalog_baseline_approved`) vs. four-eyes (`catalog_approved`) counts, security counters (`blocked_bypasses`, `otp_lockouts`), compliance rate (`100%` required), and model calls per request.
