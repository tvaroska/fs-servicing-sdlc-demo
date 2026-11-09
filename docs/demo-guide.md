# Demo Walkthrough Guide

This guide walks through the offline demo of **Springfield Savings**, covering all three customer use cases and four governance & audit scenes.

---

## 1. Launch the Demo Stack

### Option A — Full Offline Docker Compose Stack (Recommended)

```bash
bash scripts/demo.sh
```

`scripts/demo.sh` generates fresh Ed25519 keys under `secrets/`, builds all 13 containers (real LiteLLM proxy with the scripted offline model, real TypeScript card vendor, and isolated `internal: true` specialist networks), seeds four-eyes catalog approvals (`dana` + `coo`) via `docker compose --profile tools run --rm tools`, and serves the Web UI at `http://127.0.0.1:3000`.

### Option B — Local Processes (No Docker Required)

```bash
cp .env.example .env
cp ui/.env.local.example ui/.env.local
uv sync --extra dev
(cd vendor/card_services && npm ci)
(cd ui && npm ci && npm run build)
uv run python -m scripts.gen_keys
bash scripts/run_all.sh
```

---

## 2. Demo Accounts

All demo accounts share the password `password123`.

| Username | Person / Role | Surface | Seeded State |
| :--- | :--- | :--- | :--- |
| `jsmith` | **John Smith** (`customer`) | `/` & `/services` | Checking `ACC-1001` (`$5,200.00`, debit `tok_deb_1001`), Savings `ACC-1002` (`$15,000.00`), Credit card `tok_cc_4821` (ending `4821`) |
| `mjones` | **Maria Jones** (`customer`) | `/` & `/services` | Checking `ACC-2001` (`$3,400.00`), no savings account |
| `bwilson` | **Bob Wilson** (`customer`) | `/` & `/services` | Checking `ACC-3001` (`$820.00`) |
| `priya` | **Priya Nair** (`ops`) | `/staff/queue` | Operations queue, outbound call-back log, customer handoffs, and fraud/takeover cases |
| `dana` | **Dana Vance** (`risk`) | `/staff/catalog` | First-line risk review, per-skill data scope assignment, and emergency suspension |
| `coo` | **Chief Operating Officer** (`coo`) | `/staff/catalog` | Four-eyes second approval and broad-scope send-back |
| `auditor` | **External Auditor** (`auditor`) | `/staff/auditor` | Independent hash-chain, anchor, cross-log, and compliance scorecard |

![Springfield Savings Sign-In](images/01-sign-in.png)

---

## 3. Customer Servicing Scenes

### Scene 1 — Use Case 1: Simple Card Freeze (`jsmith`)

1. Sign in as `jsmith` / `password123`.
2. In **Chat & Notices**, send:
   `Please freeze my credit card ending 4821`
3. **What happens:**
   - The orchestrator makes **1** model call via `model-gateway` (`:4000`), receiving a tool call referencing the opaque handle `credit card ending 4821`.
   - Policy requires `none` (protective action).
   - `egress` (`:8030`) strips internal `fs.*` metadata, verifies `card_services` is `approved`, sends only `card_token` (`tok_cc_4821`) and an opaque `vcall_<ulid>` ID to the external TypeScript card processor (`:8401`), and logs `fields_sent: ["card_token"]`.

![Use Case 1 — Card Freeze via Chat](images/02-uc1-card-freeze-chat.png)

4. Switch to the **Services** tab (`/services`) to see forms generated directly from the approved catalog. Submitting **Freeze Credit Card** from the form executes through the exact same policy, egress guard, and audit ledger with **0 model calls**.

![Approved Servicing Catalog Forms](images/03-services-catalog-forms.png)

---

### Scene 2 — Use Case 2: Multi-Turn Savings Account Opening (`mjones`)

1. Log out and sign in as `mjones` / `password123`.
2. **Turn 1 (Human typo):** Send `I want to open a savings account with $7500`.
   - Core banking checks `ACC-2001` (`$3,400.00`), refuses with `insufficient_funds`, and because `$7,500 / 10` fits within the balance, the deterministic template replies with the exact balance and asks: *"Did you mean $750.00?"*
3. **Turn 2 (Correction & memory):** Send `Yes, make it $750`.
   - Conversation memory carries forward the account type and funding account. The LangGraph `open_account` specialist runs `eligibility -> sanctions -> disclosure -> ready` and returns an approval card displaying the `savings-v1` rate and fee disclosure.

![Use Case 2 — Open Savings Approval & Disclosure](images/04-uc2-open-savings-disclosure.png)

4. **Turn 3 (Out-of-scope rate advice):** Send `Is this the best rate you have?` (or click **I Review & Consent to This Change** first).
   - Rate advice opens a `rate_question` handoff in Priya's queue without losing the prepared application. Once Maria clicks consent, `open_account` executes `verify_token -> fund -> open -> receipt` using `(jti, step)` idempotency keys (`fund`, `open`).

---

### Scene 3 — Use Case 3: Compound House Move (`jsmith` + `priya`)

1. Log out and sign in as `jsmith` / `password123`.
2. **Turn 1:** Send:
   `I'm moving to 742 Evrgreen Ter on the 15th. Hold my mail until then, and close my checking.`
   - The orchestrator records `plan_made` and queues three actions in `plan_order`: `address_change -> mail_hold -> close_account`.
   - `address_change` standardizes the misspelled street against `config/address_fixture.yaml` (`742 Evergreen Ter, Springfield, IL 62704`) and asks whether there is an apartment number and whether to keep the PO Box on file.
3. **Turn 2:** Reply `No apartment, keep the PO Box`.
4. **Consent + OTP Typo Retry:**
   - Click **I Review & Consent to This Change** on the `address_change` card. A 6-digit SMS code appears in the **Simulated Phone (SMS)** panel on the right.
   - Enter `000000` first to see the human-error retry message (`2 attempts left`).
   - Enter the real 6-digit code from the Phone panel.
   - Address Change executes (sending a physical/mail notice to the **old** address on file), Mail Hold runs immediately (`policy: none`), and Close Account presents its approval card (`balance >= $1,000` + address changed within 30 days -> `consent + otp + staff`).
   - Click **I Review & Consent to This Change** on `close_account`. Because John verified his OTP less than 10 minutes ago in the same request, the **10-minute OTP reuse window** satisfies `otp` automatically and routes the request to **Priya's Queue**.

![Use Case 3 — Compound Move, OTP Window & Notices](images/05-uc3-moving-otp-and-notices.png)

---

## 4. Governance, Risk & Audit Scenes

### Trust Scene A — Attack & Takeover Defenses

1. **Prompt injection & handle miss:** Asking to close another customer's account (`ACC-2001` or `CUST002`) never reaches a tool parameter because `customer_id` does not exist in `ServicingToolset`; unowned account lookups record a `blocked_attempt`.
2. **Three wrong OTP codes:** Entering three bad codes locks the approval (`otp_locked`), sends SMS and email takeover alerts, and opens a `possible_takeover` case in Priya's queue.
3. **Two-step bypass:** In Docker Compose, specialists sit on `internal: true` bridges with no external route; calling `core:8020` directly without a signed `x-fs-approval-token` returns `403 Forbidden` and logs `blocked_attempt`.

---

### Trust Scene C — Priya's Operations Queue & Call-Back Gate (`priya`)

1. Sign in as `priya` / `password123` (`/staff/queue`).
2. Notice the **Approve** button on John's `$5,200.00` account closure is disabled with `"Log the call-back first."`, alongside Maria's `rate_question` handoff and any `possible_takeover` / `fraud_case` alerts.

![Trust Scene C — Priya's Queue & Call-Back Gate](images/06-priya-queue-callback-gate.png)

3. Enter call-back verification notes, click **Log Call-Back (Reached)**, and then click **Approve**.
   - Control Plane mints the single-use approval JWS and resumes the `close_account` ADK `Workflow`: `transfer ($5,200 -> ACC-1002) -> close (ACC-1001) -> cancel_debit_card (tok_deb_1001)`.

---

### Trust Scene B — Vendor v2 Update, Broad Scope Warning & Kill Switch (`dana` + `coo`)

1. Sign in as `dana` / `password123` and open **Agent Catalog** (`/staff/catalog`).
2. Upload the signed `card_services` v2 Agent Card (which adds `replace_card` requesting `mailing_address`). It lands in `pending` status after Ed25519 signature verification against `config/vendors.yaml`.
3. Check **Grant personal data to all skills (`*`)** and submit Risk review.
4. Sign in as `coo` / `password123` on `/staff/catalog`: the card displays the red `broad_personal_data` warning banner because `mailing_address` was granted across skills.

![Trust Scene B — COO Broad Personal Data Flag](images/07-catalog-broad-scope-review.png)

5. Enter a reason (`Restrict mailing_address to replace_card only`) and click **Send Back**. `dana` resubmits with `freeze_card: card_token` and `replace_card: card_token, mailing_address`, and `coo` clicks **Second Approve (Go Live)**.
6. Clicking **Suspend Agent & Revoke Keys** immediately revokes caller keys across `core`, `model-gateway`, and `egress`; any subsequent card-freeze request gracefully degrades into a `vendor_unavailable` human handoff.

---

### Trust Scene D — Independent Auditor Scorecard (`auditor`)

1. Sign in as `auditor` / `password123` and open **Auditor Check** (`/staff/auditor`), or run the CLI directly (in Docker Compose via `docker compose --profile tools run --rm tools uv run --no-sync python -m scripts.auditor_check`, or locally):
   ```bash
   uv run python -m scripts.auditor_check --records-url http://localhost:8010
   ```
2. Verify `AUDIT PASS` (`100.0%` compliance): hash chain verified, daily `anchors.log` matched, `Logs Agree` across all 5 sources (`events`, `model_calls`, `outside_calls`, `agent_outbound == agent_inbound`, and vendor `/reconciliation`), `0` actions missing approval, `0` fields over-shared, and model calls counted per request (`0` for form requests, `>= 1` for chat requests).

![Trust Scene D — Independent Auditor Scorecard](images/08-auditor-scorecard.png)

3. Click any `req_<ulid>` in the table to inspect its signed per-request event timeline (`/staff/audit/[requestId]`), stamped versions (`policy_sha`, `agent_cards`, `image_digests`), and redacted call metadata.

![Per-Request Signed Audit Timeline](images/09-request-audit-timeline.png)
