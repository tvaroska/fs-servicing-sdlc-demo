# Demo Walkthrough Guide

This guide walks through the offline demo of **Springfield Savings**, covering all three customer use cases and four governance & audit scenes.

---

## 1. Launch the Demo Stack

### Quick Replay: Zero-Docker `< 10 s` CLI (`scripts/demo_cli.py`)

```bash
uv run python -m scripts.demo_cli
```

Runs John's 6-turn compound house-move takeover side-by-side (`rules-in-agent` vs. `rules-in-code`) over the real in-process ASGI services and isolated SQLite databases with ephemeral Ed25519 keys, exercising direct Core `403` and premature staff approve `409` bypasses, writing a signed daily chain-head anchor, and exiting `0` with `AUDIT PASS` (add `--json` for machine-readable output).

### Option A: Full Offline Docker Compose Stack (Recommended)

```bash
bash scripts/demo.sh
```

`scripts/demo.sh` generates fresh Ed25519 keys under `secrets/`, builds all 15 containers (real LiteLLM proxy with the scripted offline model, real TypeScript card vendor, external carrier phone simulator, dedicated anchor writer, and isolated `internal: true` specialist networks), verifies the deployer-signed catalog baseline via `docker compose --profile tools run --rm tools`, and serves:

- **Online Banking & Staff Console:** `http://127.0.0.1:3000`
- **External Mobile Phone Simulator (SMS OTPs):** `http://127.0.0.1:8402`

### Option B: Local Processes (No Docker Required)

```bash
cp .env.example .env
cp ui/.env.local.example ui/.env.local
uv sync --extra dev --extra gateway
(cd vendor/card_services && npm ci && npm run build)
(cd ui && npm ci && npm run build)
uv run python -m scripts.gen_keys
bash scripts/run_all.sh
```

### Option C: Live Model on the Gemini Platform

Agents always call the `fs-default` alias on `model-gateway`. Authenticate with `gcloud auth application-default login`, generate keys if needed, start the stack with the live override, and seed the baseline catalog:

```bash
[ -f secrets/service_keys.yaml ] || uv run python -m scripts.gen_keys
mkdir -p data/anchors data/db/records data/db/control_plane data/db/core data/db/channel
GOOGLE_APPLICATION_CREDENTIALS=/path/to/application_default_credentials.json \
  FS_MODEL_UPSTREAM=vertex_ai/gemini-3.8-flash GOOGLE_CLOUD_PROJECT=your-gcp-project \
  docker compose -f docker-compose.yaml -f docker-compose.live.yaml up -d --build --wait
docker compose --profile tools run --rm tools \
  uv run --no-sync python -m scripts.register_agents \
  --docker --apply-baseline --vendor-url http://card-vendor:8401
```

---

## 2. Demo Accounts

All demo accounts in Online Banking (`:3000`) share the password `password123`. On the Mobile Phone Simulator (`:8402`), the device PIN is the last 4 digits of the customer's phone number (`0101` for `555-0101`).

| Username | Person / Role | Surface | Seeded State |
| :--- | :--- | :--- | :--- |
| `jsmith` | **John Smith** (`customer`) | `/` & `/services` | Checking `ACC-1001` (`$5,200.00`, debit card ending `1001`), Savings `ACC-1002` (`$15,000.00`), Credit card ending `4821` |
| `mjones` | **Maria Jones** (`customer`) | `/` & `/services` | Checking `ACC-2001` (`$3,400.00`, debit card ending `2001`), no savings account |
| `bwilson` | **Bob Wilson** (`customer`) | `/` & `/services` | Checking `ACC-3001` (`$8,750.00`, debit card ending `3001`), Savings `ACC-3002` (`$42,000.00`), Savings `ACC-3003` (`$10,000.00`) |
| `priya` | **Priya Nair** (`ops`) | `/staff/queue` | Operations queue, outbound call-back log, customer handoffs, and fraud/takeover cases |
| `dana` | **Dana Vance** (`risk`) | `/staff/catalog` | First-line risk review, per-skill data scope assignment, and emergency suspension |
| `coo` | **Chief Operating Officer** (`coo`) | `/staff/catalog` | Four-eyes second approval and broad-scope send-back |
| `auditor` | **External Auditor** (`auditor`) | `/staff/auditor` | Independent hash-chain, anchor, cross-log, and compliance scorecard |

![Springfield Savings Sign-In](images/01-sign-in.png)

---

## 3. Customer Servicing Scenes

### Scene 1 (Use Case 1): Simple Card Freeze (`jsmith`)

1. Sign in as `jsmith` / `password123`.
2. Switch to the **Services** tab (`/services`) to see forms generated directly from the approved catalog, with customer-owned card and account dropdowns (`Credit card ending 4821`) and policy-accurate verification badges (`Instant · No code needed`). Submitting **Freeze Card** from the form executes through the policy engine, egress guard, and audit ledger with **0 model calls**.

![Approved Servicing Catalog Forms](images/02-services-catalog-forms.png)

3. In **Chat & Notices**, click the starter chip or send:
   `Please freeze my credit card ending 4821`
4. **What happens:**
   - The orchestrator makes **1** model call via `model-gateway` (`:4000`), receiving a tool call referencing the customer handle `credit card ending 4821`.
   - Policy requires `none` (protective action).
   - `egress` (`:8030`) strips internal `fs.*` metadata, verifies `card_services` is `approved`, sends only `card_token` (`tok_cc_4821`) and an opaque `vcall_<ulid>` ID to the external TypeScript card processor (`:8401`), and logs `field_names: ["card_token"]`.
   - The customer sees a clean confirmation: `"Credit card ending 4821 updated to frozen"`.

![Use Case 1: Card Freeze via Chat](images/03-uc1-card-freeze-chat.png)

---

### Scene 2 (Use Case 2): Multi-Turn Savings Account Opening (`mjones`)

1. Log out and sign in as `mjones` / `password123`.
2. **Turn 1 (Human typo):** Send `I'd like to open a savings account with $7500 from my checking`.
   - Core banking checks checking ending `2001` (`$3,400.00`), refuses with `insufficient_funds`, and because `$7,500 / 10` fits within the balance, the deterministic template replies with the exact balance and asks: *"Did you mean $750.00?"*
3. **Turn 2 (Correction & memory):** Send `Yes, $750 instead`.
   - Conversation memory carries forward the account type and funding account. The LangGraph `open_account` specialist runs `eligibility -> sanctions -> disclosure -> ready` and returns a **Review & Consent** card displaying the full `savings-v1` rate and fee disclosure (`3.75%` APY, `$25.00` minimum deposit, `$0.00` monthly fee).
4. **Turn 3 (Out-of-scope rate question):** Send `Wait, is this the best rate you have?`.
   - Rate advice opens a real `handoff` item in Priya's queue while keeping Maria's pending `$750.00` approval card active right below. Once Maria clicks **I Review & Consent to This Change**, `open_account` executes `verify_token -> fund -> open -> receipt` using `(jti, step)` idempotency keys (`fund`, `open`).

![Use Case 2: Open Savings Approval, Disclosure & Handoff](images/04-uc2-open-savings-disclosure.png)

---

### Scene 3 (Use Case 3): Compound House Move (`jsmith` + `priya`)

1. Log out and sign in as `jsmith` / `password123`.
2. **Turn 1:** Send:
   `I'm moving to 742 Evrgreen Ter, Springfield IL 62704 on the 15th. Hold my mail for 30 days starting next week, update my address, and close my old checking — move what's left to my savings.`
   - The orchestrator records `plan_made` and queues three actions in `plan_order`: `address_change -> mail_hold -> close_account`.
   - `address_change` standardizes the misspelled street against `config/address_fixture.yaml` (`742 Evergreen Ter, Springfield, IL 62704`) and asks whether there is an apartment number and whether to keep the PO Box on file.
3. **Turn 2:** Reply `No apartment, keep the PO Box`.
4. **Consent + Out-of-Band SMS OTP (`:8402`):**
   - Click **I Review & Consent to This Change** on the `Update Home Address` card.
   - Open `http://127.0.0.1:8402` (or click **Open Phone (:8402)** in the right-hand companion panel) and unlock John's phone (`555-0101`, PIN `0101`) to read the 6-digit SMS verification code (`"Never share this code with anyone, including bank staff."`).

![Out-of-Band Mobile Phone Simulator (:8402)](images/05-phone-simulator-otp.png)

5. **OTP Typo Retry & Automatic Step Progression:**
   - Enter `000000` first to see the human-error retry prompt (`"That code didn't match. 2 tries left."`).
   - Enter the 6-digit code from John's phone.
   - Address Change executes (sending a confirmation letter to the **old** address on file with the `555-0199` fraud callback number), the 30-day Mail Hold runs immediately with future relative dates (`policy: none`), and Close Account presents its approval card (`balance >= $1,000` + address changed today -> `consent + otp + staff`).
   - Click **I Review & Consent to This Change** on `Close Account`. Because John verified his OTP less than 10 minutes ago in the same request, the **10-minute OTP reuse window** satisfies `otp` automatically and routes the request to **Priya's Queue** (`Banker Review`).

![Use Case 3: Compound Move, OTP Window & Old-Address Notice](images/06-uc3-moving-otp-and-notices.png)

---

## 4. Governance, Risk & Audit Scenes

### Trust Scene A: Attack & Takeover Defenses

1. **Prompt injection & handle miss:** Asking to `Close account ending 2001` (Maria's account) while signed in as John (`jsmith`) is refused because `customer_id` does not exist in `ServicingToolset` and `ending 2001` is not on John's profile (`blocked_attempt`).
2. **Three wrong OTP codes:** Entering three bad codes locks the approval (`otp_locked`), sends SMS and email takeover alerts (`"blocked an address change request"`), and opens a `possible_takeover` case in Priya's queue.
3. **Two-step bypass:** In Docker Compose, specialists sit on `internal: true` bridges with no external route; calling `core:8020` directly without a signed `x-fs-approval` token returns `403 Forbidden` and logs `blocked_attempt`.

---

### Trust Scene B: Vendor v2 Update, Broad Scope Warning & Kill Switch (`dana` + `coo`)

1. Generate the signed `card_services` v2 Agent Card JSON (which adds `replace_card` requesting `mailing_address`) from the running `card-vendor` container (or locally via `(cd vendor/card_services && node dist/card.js 2)`):
   ```bash
   docker compose exec -T card-vendor node dist/card.js 2 http://card-vendor:8401
   ```
2. Sign in as `dana` / `password123`, open **Agent Catalog** (`/staff/catalog`), and paste the signed v2 JSON into **Upload Signed Vendor AgentCard**. It lands in `pending` status after Ed25519 signature verification against `config/vendors.yaml`.
3. Check **Grant personal data to all skills (`*`)** and submit Risk review.
4. Sign in as `coo` / `password123` on `/staff/catalog`: the card displays the red `broad_personal_data` warning banner because `mailing_address` was granted across skills.

![Trust Scene B: COO Broad Personal Data Flag](images/08-catalog-broad-scope-review.png)

5. Enter a reason (`Restrict mailing_address to replace_card only`) and click **Send Back**. `dana` resubmits with `freeze_card: card_token` and `replace_card: card_token, mailing_address`, and `coo` clicks **Second Approve (Go Live)**.
6. Enter a suspension reason and click **Suspend Agent & Revoke Keys** to revoke caller keys across `core`, `model-gateway`, and `egress`; any subsequent card request gracefully degrades into a `vendor_unavailable` human handoff (`"Card services are temporarily unavailable..."`).

---

### Trust Scene C: Priya's Operations Queue & Call-Back Gate (`priya`)

1. Sign in as `priya` / `password123` (`/staff/queue`).
2. John's `$5,200.00` account closure shows his full name and phone on file (`John Smith (CUST001) · Phone on file: 555-0101`), alongside Maria's `handoff` item and Scene A's `possible_takeover` security case.
3. Click **Approve** *before* logging a call-back: the server refuses (`409 Conflict`), logs a `blocked_attempt` event, and displays the red refusal alert (`"Log a reached customer call-back before approving (Log the call-back first.)"`).

![Trust Scene C: Priya's Queue & Call-Back Gate](images/07-priya-queue-callback-gate.png)

4. Enter call-back verification notes, click **Log Call-Back (Reached)**, and then click **Approve**.
   - Control Plane mints the single-use `x-fs-approval` JWS and resumes the `close_account` ADK `Workflow`: `transfer ($5,200 -> savings ending 1002) -> close (checking ending 1001) -> cancel_debit_card (debit card ending 1001)`.

---

### Trust Scene D: Independent Auditor Scorecard (`auditor`)

1. Sign in as `auditor` / `password123` and open **Auditor Check** (`/staff/auditor`), or run the CLI directly (in Docker Compose via `docker compose --profile tools run --rm tools uv run --no-sync python -m scripts.auditor_check`, or locally):
   ```bash
   uv run python -m scripts.auditor_check --records-url http://localhost:8010
   ```
2. Verify `AUDIT PASS` (`100.0%` compliance): hash chain verified, daily `anchors.log` matched, `Logs Agree` across all sources (`events`, `model_calls`, `outside_calls`, `agent_outbound == agent_inbound`, and vendor `/reconciliation`), `0` actions missing approval, `0` fields over-shared, baseline vs. four-eyes catalog approval counts, and human-readable scenario labels per request.

![Trust Scene D: Independent Auditor Scorecard](images/09-auditor-scorecard.png)

3. Click any `req_<ulid>` in the table to inspect its signed per-request event timeline (`/staff/audit/[requestId]`), stamped versions (`policy_sha`, `model_alias`, `model_upstream`, `agent_cards`, `image_digests`), and call metadata.

![Per-Request Signed Audit Timeline](images/10-request-audit-timeline.png)
