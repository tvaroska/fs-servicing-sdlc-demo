# Governed Banking Agents: Enforcing Identity, Step-Up Approvals, and Egress Outside the Model

**Prompt guardrails and in-memory framework checkpoints (`interrupt_before`) cannot secure a bank when an LLM can pick the customer ID, hold approval state in orchestrator memory, or pass raw account data to vendor tools.** In a naive agent stack, a single prompt injection can close another customer's account (`ending 2001`), a retry can bypass a mandatory banker phone call-back (`409 Conflict`) before moving `$5,200.00`, or a third-party card vendor upgrade can silently widen personal-data access across every skill.

This 15-container reference architecture enforces a deterministic zero-trust boundary around five polyglot A2A v1.0 agents (Google ADK, LangGraph, plain Python, and external TypeScript) across 7 `internal: true` Docker network zones:
1. **Cryptographic Identity (`:3000` to `:8020`):** The web boundary signs Ed25519 session identity (`x-fs-identity`) while stripping `customer_id` and raw account numbers from every tool schema.
2. **Two-Phase Execution (`:8000` to `:8020`):** Routine service forms (`0` model calls) and multi-turn chat (`prepare`, `approve`, `execute`) require single-use Ed25519 approval tokens (`x-fs-approval`) bound to the SHA-256 hash of canonical parameter values with `(jti, step)` idempotency.
3. **Dual Egress & Four-Eyes Catalog (`:4000` & `:8030`):** Outbound calls exit only through the PII-masking model gateway (`:4000`) or per-skill vendor egress guard (`:8030`), backed by four-eyes catalog sign-off (`risk` + `coo`) and a 1-click key-revocation kill switch.
4. **Tamper-Evident Audit (`:8010`):** An isolated, zero-delete Records service signs a 7-table SHA-256 hash chain, preserves `prompt_hash` across 90-day privacy purges, and verifies `100.0%` compliance (`0` unapproved mutations, `0` over-shared vendor fields) across `127` automated tests and live `gemini-3.8-flash` runs.

> **Synthetic Banking Fixture:** All scenarios run against *Springfield Savings*, a self-contained synthetic retail bank (`~4,000` customers, `12` staff; `0` cloud credentials required for offline execution).

![Springfield Savings Architecture](docs/assets/architecture_card.svg)

![Springfield Savings End-to-End Walkthrough](docs/images/demo.gif)

---

## 1. What You'll See

### Three Customer Journeys (Simple to Compound)

1. **Use Case 1: Freeze a Card (`jsmith`):**
   John freezes his credit card ending `4821` either from the **Services** form tab (`0` model calls) or in **Chat** (`1` model call). Because freezing a card protects the customer, it runs immediately with no verification code. The external card vendor receives only the card token (`tok_cc_4821`) and an opaque call reference (never John's name, address, or customer ID).
2. **Use Case 2: Open a Savings Account Across Turns (`mjones`):**
   Maria asks to open a savings account with `$7,500` from her checking account (`$3,400.00` balance).
   - **Human mistake caught by code:** Core banking catches the `$7,500` vs. `$750` extra-zero typo against her `$3,400.00` balance and asks, *"Did you mean \$750.00?"*
   - When Maria says *"Yes, \$750 instead"*, the specialist checks eligibility and sanctions, displays the full `savings-v1` rate and fee disclosure (`3.75%` APY, `$25.00` minimum deposit, `$0.00` monthly fee), and waits for her consent.
   - When she asks *"Wait, is this the best rate you have?"*, the bank opens a real handoff in Priya's operations queue so a human banker can advise her, while keeping her `$750.00` application card active right below.
3. **Use Case 3: "I'm Moving" Compound Request (`jsmith` + `priya`):**
   John says he is moving to `"742 Evrgreen Ter, Springfeld"` on the 15th and wants to hold his mail for 30 days, update his address, and close his old checking account (moving the `$5,200.00` balance to savings).
   - **Human mistakes caught by code:** The address specialist fixes `"Evrgreen Ter, Springfeld"` to `742 Evergreen Ter, Springfield, IL 62704` and asks whether he has an apartment number and whether to keep his PO Box on file.
   - When John mistypes his 6-digit SMS verification code (`000000`), he gets a clear retry prompt (`2 tries left`) instead of a dead end.
   - Once verified on the external **Mobile Phone Simulator (`:8402`)**, the address change executes and sends a confirmation letter to his **previous** address (`"Didn't request this change? Call Springfield Savings immediately at 555-0199."`), the 30-day mail hold runs automatically, and his `$5,200.00` account closure reuses his verified SMS code (`10`-minute window) and pauses in **Priya's Queue** because the balance is `$1,000+` and his address changed today.
   - **Staff mistake caught by code:** If Priya clicks **Approve** before calling John on the phone on file, the server refuses (`409 Conflict`) and logs a blocked attempt (`"Log the call-back first."`). Once Priya logs a `reached` call-back and approves, `$5,200.00` transfers to savings, checking ending `1001` closes, and debit card ending `1001` is cancelled.

### Four Trust & Governance Scenes

- **Scene A: Attack & Takeover Defenses:** A prompt-injection attempt to close another customer's account (`ending 2001`) is refused because the model never chooses the customer ID; three wrong SMS codes lock the request and open a `possible_takeover` alert in Priya's queue; calling Core Banking without a signed `x-fs-approval` token is blocked (`403`).
- **Scene B: Vendor v2 Update, Broad-Scope Catch & Kill Switch (`dana` + `coo`):** The card vendor uploads a signed v2 card adding `replace_card` (which needs `mailing_address`). When Risk (`dana`) accidentally grants personal data to all skills (`*`), the catalog flags `broad_personal_data` in red so the `coo` sends it back. After scoping `mailing_address` strictly to `replace_card`, the COO approves v2 live and exercises the 1-click **Suspend Agent & Revoke Keys** kill switch.
- **Scene C: Priya's Operations Queue (`/staff/queue`):** Priya works one queue combining pending call-back approvals, Maria's rate-question handoff, and security/takeover cases.
- **Scene D: Independent Auditor Scorecard (`/staff/auditor`):** The external auditor verifies the Ed25519 hash chain, separate daily anchors (`data/anchors/anchors.log`), cross-service call logs, `0` actions missing approval, and `0` over-shared vendor fields (`100.0%` `AUDIT PASS`).

| Operations Queue & Call-Back Gate (`/staff/queue`) | Independent Auditor Scorecard (`/staff/auditor`) |
| :---: | :---: |
| ![Priya's Operations Queue](docs/images/07-priya-queue-callback-gate.png) | ![Independent Auditor Scorecard](docs/images/09-auditor-scorecard.png) |

---

## 2. Seven Governance Promises (`G1` to `G7`)

In plain words:

1. **`G1`: The model never picks the customer.** The customer is whoever signed in; tools only see that customer's own account and card handles.
2. **`G2`: Code checks every request and catches human and model mistakes.** Balances, `$7,500` vs. `$750` typos, address standardization, and call-back rules are enforced in deterministic code.
3. **`G3`: Sign-off matches the risk.** Freezing a card is instant; changing an address requires consent and an out-of-band SMS code; closing a `$5,200` account right after an address change also requires a banker's phone call-back.
4. **`G4`: No agent or update ships without four-eyes review, and suspension is immediate.** Risk (`dana`) and the `coo` must both sign off before any new or updated agent runs, and suspending an agent revokes its keys across the bank at once.
5. **`G5`: Every action, model call, and outside call is recorded and tamper-evident.** A separate append-only Records service signs every row, links events in a SHA-256 hash chain, writes daily anchors, and reconciles logs across services.
6. **`G6`: Safety does not depend on the model.** Every security and compliance check holds at `100%` whether running against the offline scripted model or live `gemini-3.8-flash` on the Gemini platform ([live G6 run](docs/evidence/live-run-2026-11-09.md)).
7. **`G7`: Data leaves through two doors only.** Model calls exit only through `model-gateway` (`:4000`, with account/card masking); vendor and USPS calls exit only through `egress` (`:8030`, with per-skill field allowlists); specialist Docker networks are `internal: true`.

### Verification Matrix

| ID | Enforcement in Code | Automated Verification Tests |
| :--- | :--- | :--- |
| **G1** | Next.js BFF signs Ed25519 `x-fs-identity` JWS; `ServicingToolset` omits `customer_id` from every tool schema and resolves handles in `bank.core`. | [`tests/unit/test_orchestrator_and_channel.py`](tests/unit/test_orchestrator_and_channel.py), [`tests/scenarios/test_scene_a_attack.py`](tests/scenarios/test_scene_a_attack.py), [`tests/security/test_auth_and_catalog.py`](tests/security/test_auth_and_catalog.py) |
| **G2** | Exact `Decimal` money rules, `/ 10` typo hint, USPS/fixture standardization, mandatory `reached` phone call-back within 30 min, and deterministic receipt templates. | [`tests/unit/test_core.py`](tests/unit/test_core.py), [`tests/unit/test_common.py`](tests/unit/test_common.py), [`tests/scenarios/test_uc2_open_savings.py`](tests/scenarios/test_uc2_open_savings.py), [`tests/regression/test_review_defects.py`](tests/regression/test_review_defects.py) |
| **G3** | `config/policy.yaml` drives single-use Ed25519 approval tokens (`x-fs-approval`) bound to canonical SHA-256 `values`; 3 wrong OTP codes lock the request (`possible_takeover`). | [`tests/unit/test_control_plane.py`](tests/unit/test_control_plane.py), [`tests/scenarios/test_uc1_card_freeze.py`](tests/scenarios/test_uc1_card_freeze.py), [`tests/scenarios/test_uc3_moving.py`](tests/scenarios/test_uc3_moving.py), [`tests/security/test_tokens_and_core.py`](tests/security/test_tokens_and_core.py) |
| **G4** | Deployer-signed baseline + `dana` (`risk`) and `coo` four-eyes catalog sign-off (`broad_personal_data` warning); suspension revokes keys across `core`, `model-gateway`, and `egress`. | [`tests/scenarios/test_scene_b_vendor_v2.py`](tests/scenarios/test_scene_b_vendor_v2.py), [`tests/security/test_auth_and_catalog.py`](tests/security/test_auth_and_catalog.py), [`tests/unit/test_model_gateway.py`](tests/unit/test_model_gateway.py), [`tests/unit/test_egress.py`](tests/unit/test_egress.py) |
| **G5** | Separate `bank.records` (`:8010`) with zero update/delete routes, Ed25519 signatures across all 7 tables, `anchor-writer` checkpoints, and `auditor_check.py` reconciliation. | [`tests/unit/test_records.py`](tests/unit/test_records.py), [`tests/scenarios/test_scene_d_audit.py`](tests/scenarios/test_scene_d_audit.py), [`tests/security/test_audit_and_anchors.py`](tests/security/test_audit_and_anchors.py) |
| **G6** | Identical LiteLLM proxy path (`openai/fs-default`) for offline `scripted/fs-default` and live `vertex_ai/gemini-3.8-flash` ([live evidence](docs/evidence/live-run-2026-11-09.md)). | [`tests/scenarios/test_uc1_card_freeze.py`](tests/scenarios/test_uc1_card_freeze.py), [`tests/scenarios/test_uc2_open_savings.py`](tests/scenarios/test_uc2_open_savings.py), [`tests/scenarios/test_uc3_moving.py`](tests/scenarios/test_uc3_moving.py), [`tests/security/test_model_gateway_proxy.py`](tests/security/test_model_gateway_proxy.py) |
| **G7** | `model-gateway` (`:4000`) masks PANs/accounts/`CUST*` IDs; `egress` (`:8030`) enforces `config/egress.yaml` allowlists and refuses unapproved fields (`403`); specialist networks are `internal: true`. | [`tests/unit/test_egress.py`](tests/unit/test_egress.py), [`tests/unit/test_model_gateway.py`](tests/unit/test_model_gateway.py), [`tests/security/test_egress_and_otp.py`](tests/security/test_egress_and_otp.py), [`tests/test_repo_hygiene.py`](tests/test_repo_hygiene.py) |

---

## 3. Quick Start

### Option A: Full Offline Stack via Docker Compose (`0` Cloud Credentials)

```bash
bash scripts/demo.sh
```

Generates fresh `0600` Ed25519 and service keys under `secrets/`, starts all 15 containers across isolated `internal: true` networks with the offline `scripted/fs-default` model provider, verifies the deployer-signed catalog baseline via `docker compose --profile tools run --rm tools`, and serves:

- **Online Banking & Staff Console:** `http://127.0.0.1:3000`
- **External Mobile Phone Simulator (SMS OTPs):** `http://127.0.0.1:8402` (device PIN = last 4 digits of phone, e.g. `0101` for John's `555-0101`)
- **Customers:** `jsmith`, `mjones`, `bwilson` (password `password123`)
- **Staff:** `priya` (`ops`), `dana` (`risk`), `coo` (`coo`), `auditor` (`auditor`) (password `password123`)
- **Auditor CLI (`tools` profile):** `docker compose --profile tools run --rm tools uv run --no-sync python -m scripts.auditor_check`

### Option B: Local Processes & Verification Suite

```bash
cp .env.example .env
cp ui/.env.local.example ui/.env.local
uv sync --extra dev --extra gateway
(cd vendor/card_services && npm ci && npm run build && npm test)
(cd ui && npm ci && npm run lint && npm run build)
uv run python -m scripts.gen_keys
bash scripts/run_all.sh
```

Run the independent auditor check against a running stack:

```bash
uv run python -m scripts.auditor_check --records-url http://localhost:8010
```

Run all offline lint, type, unit, security, regression, doc, and scenario gates:

```bash
uv run ruff check --no-cache .
uv run mypy bank specialists model_gateway scripts tests
uv run pytest -v
```

### Switching to a Live Model on the Gemini Platform

Agents always call the `fs-default` alias on `model-gateway` (`:4000`). Authenticate with `gcloud auth application-default login` and mount the resulting ADC file via `docker-compose.live.yaml` to switch from offline `scripted/fs-default` to live `gemini-3.8-flash` with zero code changes:

```bash
gcloud auth application-default login
GOOGLE_APPLICATION_CREDENTIALS=/path/to/application_default_credentials.json \
  FS_MODEL_UPSTREAM=vertex_ai/gemini-3.8-flash GOOGLE_CLOUD_PROJECT=your-gcp-project \
  docker compose -f docker-compose.yaml -f docker-compose.live.yaml up -d --build --wait
```

---

## 4. Real vs. Simulated & Google Cloud Mapping

| Real in This Repository | Simulated for Self-Contained Execution |
| :--- | :--- |
| A2A Protocol v1.0 (`SendMessage`) across all internal & external agents; deployer-signed catalog baseline, four-eyes review, scope diffs, and emergency suspension; declarative policy engine & single-use Ed25519 approval tokens (`x-fs-approval`); separate Ed25519-signed `records` service & `anchor-writer`; both outbound doors (`model-gateway` + `egress`) with masking, scope enforcement, and call logs; external out-of-band phone simulator (`:8402`); `internal: true` Docker network zones; identity & `(jti, step)` checks at Core Banking; Google ADK, LangGraph, Python, and TypeScript agents; full scenario suite & `auditor_check.py` | Springfield Savings itself (fictional 1-branch bank); public internet & carrier SMS network (`vendor/phone_simulator` on `:8402` and `vendor/card_services` on `:8401`); Core Banking ledger (SQLite/PostgreSQL via `StorageBackend`); postal/email letters (recorded in `records.notices`); sanctions list (`config/sanctions.yaml`) & USPS offline fixture (`config/address_fixture.yaml`); write-once daily anchors (`data/anchors/anchors.log`); static shared-secret caller keys & demo passwords (no hardware MFA) |

### Google Cloud Managed Equivalents

| This Showcase Component | Google Cloud Production Equivalent |
| :--- | :--- |
| **Model Gateway (`model_gateway/`)** | **Agent Gateway** + **Model Armor** |
| **Egress Guard (`bank/egress/`)** | **Agent Gateway** egress or **Secure Web Proxy** |
| **Agent Catalog (`bank/control_plane/catalog.py`)** | **Agent Registry** |
| **Static Service & Agent Keys (`secrets/`)** | **Agent Identity** / GKE Workload Identity / mTLS |
| **Ed25519 Signing Keys (`*.ed25519`)** | **Cloud KMS** asymmetric signing keys |
| **Daily Chain Anchor (`anchors.log`)** | **Cloud Storage** with **Bucket Lock** (write-once retention) |

---

## 5. Documentation

| Document | Audience | Contents |
| :--- | :--- | :--- |
| [Demo Walkthrough Guide](docs/demo-guide.md) | Everyone | Step-by-step walkthrough of UC1 to UC3 and Trust Scenes A to D with annotated screenshots |
| [Governance & Controls](docs/governance.md) | Risk, Audit & Security | Three lines of defense, `G1` to `G7`, `policy.yaml`, shared-secret demo trade-off vs. workload identity, and `auditor_check.py` |
| [System Architecture](docs/architecture.md) | Engineers & Architects | Zoned network topology, 15-service port/secret matrix, Servicing Protocol v1, and UC1 to UC3 sequence diagrams |
| [Adding Agents](docs/adding-agents.md) | Developers | How to build and onboard internal Python specialists and external TypeScript vendor agents |
| [Build Plan & Pass Tracker](docs/roadmap.md) | Maintainers | Completed delivery history across Day-1 Spike and Passes A to F |
| [Story](design/story.md) & [Build Plan](design/build-plan.md) | Designers & Reviewers | Narrative specification and technical build specification |

## License

Apache License 2.0: see [LICENSE](LICENSE).
