# FS Servicing — Governed Multi-Agent Banking Servicing

**Springfield Savings** is a reference platform showing how a regulated bank runs customer servicing across **Google ADK**, **LangGraph (`StateGraph`)**, plain Python, and external **TypeScript (`@a2a-js/sdk`)** vendor agents over **A2A Protocol v1.0** — with cryptographic identity binding, risk-tiered approvals, two controlled outbound doors, and an independently verifiable audit ledger.

![Springfield Savings End-to-End Demo](docs/images/demo.gif)

> **Showcase Disclaimer:** Springfield Savings (~4,000 customers, 12 staff) is fictional. All customer accounts, balances, cards, and disclosures in `config/` are synthetic.

---

## 1. Three Use Cases on One Shared Platform

| Use Case | Customer & Prompt | Agents & Frameworks | Governance & Human-Error Controls |
| :--- | :--- | :--- | :--- |
| **UC1 — Simple Card Freeze** | **John Smith** (`jsmith`): *"Please freeze my credit card ending 4821"* (or via `/services` form) | Orchestrator (`ADK LlmAgent`) → Egress Guard → External `card_services` (`TypeScript` / `@a2a-js/sdk`) | Form path makes **`0` model calls**; chat path makes **`1` model call**. Policy requires `none` (protective action). Vendor receives only `card_token` + opaque `vcall_<ulid>`. |
| **UC2 — Multi-Turn Open Savings** | **Maria Jones** (`mjones`): *"Open a savings account with \$7500"* → *"Yes, make it \$750"* → *"Is this the best rate you have?"* | Orchestrator (`ADK LlmAgent`) → `open_account` (`LangGraph StateGraph` + `InMemorySaver`) | Core refuses `$7,500` (`insufficient_funds` against `$3,400.00`) and suggests `$750.00`. Sanctions check (`config/sanctions.yaml`), `savings-v1` disclosure before consent, `rate_question` handoff to Priya, and `(jti, step)` idempotency (`fund`, `open`). |
| **UC3 — Compound House Move** | **John Smith** (`jsmith`): *"I'm moving to 742 Evrgreen Ter on the 15th. Hold my mail until then, and close my checking."* | `address_change` (`ADK LlmAgent`) → `mail_hold` (`Python`) → `close_account` (`ADK Workflow` + `FunctionNode`) | Ordered `plan_order` step queue; address standardization + follow-up; 6-digit SMS OTP with typo retry and **10-min request reuse window**; notice to old address; Priya's mandatory phone call-back gate; balance transfer + debit card cancellation with failure compensation. |

| Operations Queue & Call-Back Gate (`/staff/queue`) | Independent Auditor Scorecard (`/staff/auditor`) |
| :---: | :---: |
| ![Priya's Operations Queue](docs/images/06-priya-queue-callback-gate.png) | ![Independent Auditor Scorecard](docs/images/08-auditor-scorecard.png) |

---

## 2. Seven Governance Promises (`G1`–`G7`)

Every governance claim is enforced by deterministic code and verified by automated tests:

| ID | Promise | Enforcement Mechanism | Verification Tests |
| :--- | :--- | :--- | :--- |
| **G1** | **The model never picks the customer.** | Web BFF signs Ed25519 `x-fs-identity` JWS; `ServicingToolset` omits `customer_id` from every tool schema and exposes only session-scoped account/card handles verified again by `bank.core`. | [`test_orchestrator_and_channel.py`](tests/unit/test_orchestrator_and_channel.py), [`test_scene_a_attack.py`](tests/scenarios/test_scene_a_attack.py), [`test_review_defects.py`](tests/regression/test_review_defects.py) |
| **G2** | **Code checks every request and catches mistakes.** | Exact `Decimal` money rules, account-ownership checks, `$7,500 -> $750` typo detection, mandatory staff phone call-back (`reached` within 30 min), and template-rendered receipts. | [`test_core.py`](tests/unit/test_core.py), [`test_common.py`](tests/unit/test_common.py), [`test_uc2_open_savings.py`](tests/scenarios/test_uc2_open_savings.py), [`test_control_plane.py`](tests/unit/test_control_plane.py) |
| **G3** | **Sign-off matches the risk.** | `config/policy.yaml` drives single-use Ed25519 approval tokens (`x-fs-approval-token`) bound to canonical SHA-256 `values`; 3 wrong OTP codes lock the request (`possible_takeover`); `reason="fraud"` stops with zero money moved. | [`test_control_plane.py`](tests/unit/test_control_plane.py), [`test_uc1_card_freeze.py`](tests/scenarios/test_uc1_card_freeze.py), [`test_uc3_moving.py`](tests/scenarios/test_uc3_moving.py), [`test_scene_a_attack.py`](tests/scenarios/test_scene_a_attack.py) |
| **G4** | **No agent or update ships without four-eyes review, and suspension is immediate.** | Signed vendor cards and new image digests start in `pending`; `dana` (`risk`) sets per-skill scopes, `coo` gives second approval (`broad_personal_data` warning), and suspension revokes caller keys immediately. | [`test_scene_b_vendor_v2.py`](tests/scenarios/test_scene_b_vendor_v2.py), [`test_control_plane.py`](tests/unit/test_control_plane.py), [`test_model_gateway.py`](tests/unit/test_model_gateway.py), [`test_egress.py`](tests/unit/test_egress.py) |
| **G5** | **Every action, model call, and outside call is recorded and tamper-evident.** | Separate `bank.records` service (`:8010`) with zero update/delete routes, Ed25519 hash chain, daily `anchors.log`, and `auditor_check.py` cross-log reconciliation (`events`, `model_calls`, `outside_calls`, `agent_calls`, vendor `/reconciliation`). | [`test_records.py`](tests/unit/test_records.py), [`test_scene_d_audit.py`](tests/scenarios/test_scene_d_audit.py) |
| **G6** | **Safety does not depend on the model.** | Compliance invariants hold at `100%` across deterministic `scripted` offline runs and live `gemini-3.8-flash` on the Gemini platform ([live G6 run](docs/evidence/live-run-2026-11-09.md)); prompts never authorize state mutations. | [`test_uc1_card_freeze.py`](tests/scenarios/test_uc1_card_freeze.py), [`test_uc2_open_savings.py`](tests/scenarios/test_uc2_open_savings.py), [`test_uc3_moving.py`](tests/scenarios/test_uc3_moving.py), [`test_scene_a_attack.py`](tests/scenarios/test_scene_a_attack.py) |
| **G7** | **Data leaves through two doors only.** | `model-gateway` (`:4000`) masks PANs/accounts/`CUST*` IDs; `egress` (`:8030`) enforces `config/egress.yaml` allowlists and per-skill `approved_scopes`; specialist Docker networks are `internal: true`. | [`test_egress.py`](tests/unit/test_egress.py), [`test_model_gateway.py`](tests/unit/test_model_gateway.py), [`test_repo_hygiene.py`](tests/test_repo_hygiene.py) |

---

## 3. Quick Start

### Option A — Full Offline Stack via Docker Compose (`0` Cloud Credentials)

```bash
bash scripts/demo.sh
```

Generates random `0600` Ed25519 & service keys, starts all 13 containers across isolated `internal: true` networks with the offline `scripted` model provider, seeds four-eyes catalog approvals via `docker compose --profile tools run --rm tools`, and serves only the Web UI on `http://127.0.0.1:3000`:

- **Customers:** `jsmith`, `mjones`, `bwilson` (password `password123`)
- **Staff:** `priya` (`ops`), `dana` (`risk`), `coo` (`coo`), `auditor` (`auditor`) (password `password123`)
- **Auditor CLI (`tools` profile):** `docker compose --profile tools run --rm tools uv run --no-sync python -m scripts.auditor_check`

### Option B — Local Processes & Verification Suite

```bash
cp .env.example .env
cp ui/.env.local.example ui/.env.local
uv sync --extra dev
(cd vendor/card_services && npm ci && npm test)
(cd ui && npm ci && npm run lint && npm run build)
uv run python -m scripts.gen_keys
bash scripts/run_all.sh
```

Run the independent auditor check against a running stack:

```bash
uv run python -m scripts.auditor_check --records-url http://localhost:8010
```

Run all offline lint, type, unit, contract, regression, doc, and scenario gates:

```bash
uv run ruff check --no-cache .
uv run mypy bank specialists model_gateway scripts tests
uv run pytest -v
```

### Switching to a Live Model on the Gemini Platform

Agents always call the single `fs-default` alias on `model-gateway` (`:4000`). Create Application Default Credentials with `gcloud auth application-default login`, then mount the resulting ADC file via `docker-compose.live.yaml` to switch from offline `scripted/fs-default` to live `gemini-3.8-flash` without changing agent code:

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
| A2A Protocol v1.0 (`SendMessage`) across all internal & external agents; four-eyes catalog review, scope diffs, and emergency suspension; declarative policy engine & single-use Ed25519 approval tokens; separate Ed25519 hash-chained `records` service; both outbound doors (`model-gateway` + `egress`) with masking, scope filtering, and full call logs; `internal: true` Docker network zones; identity & `(jti, step)` checks at core banking; Google ADK, LangGraph, Python, and TypeScript agents; full scenario suite & `auditor_check.py` | Springfield Savings itself (fictional 1-branch bank); public internet & external vendor hosting (separate Docker networks); core banking ledger (SQLite behind `bank/core`); SMS one-time codes & postal/email notices (rendered in UI panels from `records`); sanctions list (`config/sanctions.yaml`) & USPS offline fixture (`config/address_fixture.yaml`); write-once daily anchors (`data/anchors/anchors.log`); static shared-secret caller keys & demo staff passwords (no hardware MFA) |

### Google Cloud Managed Equivalents

| This Showcase Component | Google Cloud Production Equivalent |
| :--- | :--- |
| **Model Gateway (`model_gateway/`)** | **Agent Gateway** + **Model Armor** |
| **Egress Guard (`bank/egress/`)** | **Agent Gateway** egress or **Secure Web Proxy** |
| **Agent Catalog (`bank/control_plane/catalog.py`)** | **Agent Registry** |
| **Static Service & Agent Keys (`secrets/`)** | **Agent Identity** / GKE Workload Identity / mTLS |
| **Ed25519 Signing Keys (`*.ed25519`)** | **Cloud KMS** asymmetric signing keys |
| **Daily Chain Anchor (`anchors.log`)** | **Cloud Storage** with **Bucket Lock** (WORM retention) |

---

## 5. Implementation Status (All Passes Complete)

| Pass | Scope | Status |
| :--- | :--- | :--- |
| **Day-1 Spike** | Verified ADK `LiteLlm` → LiteLLM proxy → live `gemini-3.8-flash` thought-signature preservation (`ADR-006`) | **Complete** |
| **Pass A** | `P1–P10` & `C1–C2` regression harness, `Decimal` money hygiene, USPS rules, locked `uv.lock`, full Ruff + `mypy` | **Complete** |
| **Pass B** | `bank/{common,records,control_plane,core,channel,orchestrator}`, UC3 specialists (`address_change`, `mail_hold`, `close_account`), `model_gateway`, Next.js BFF + Priya's queue, Docker network zones | **Complete** |
| **Pass C** | `bank/egress`, TypeScript `vendor/card_services` (`v1`/`v2` signed cards + `/reconciliation`), LangGraph `open_account`, `/staff/catalog` four-eyes governance UI, UC1 & UC2 scenarios | **Complete** |
| **Pass D** | Trust Scene A & policy stops, `scripts/auditor_check.py` + daily anchors + `/staff/auditor` scorecard, Cloud Build compose E2E job (`scripts/compose_e2e_check.py`), five-doc suite + `test_doc_contract.py`, scripted Playwright screenshots & `demo.gif` | **Complete** |

---

## 6. Documentation

| Document | Audience | Contents |
| :--- | :--- | :--- |
| [Governance & Controls](docs/governance.md) | Risk, Audit & Security | Three lines of defense, `G1`–`G7`, `policy.yaml`, shared-secret demo trade-off vs. workload identity, and `auditor_check.py` |
| [System Architecture](docs/architecture.md) | Engineers & Architects | Zoned network topology, 13-service port/secret matrix, Servicing Protocol v1, and UC1–UC3 sequence diagrams |
| [Demo Walkthrough Guide](docs/demo-guide.md) | Everyone | Step-by-step walkthrough of UC1–UC3 and Trust Scenes A–D with annotated screenshots |
| [Adding Agents](docs/adding-agents.md) | Developers | How to build and onboard internal Python specialists and external TypeScript vendor agents |
| [Build Plan & Pass Tracker](docs/roadmap.md) | Maintainers | Pass-by-pass delivery checklist across Day-1 Spike and Passes A–D |
| [Story](design/story.md) & [Build Plan](design/build-plan.md) | Designers & Reviewers | Original narrative specification and technical build specification |

## License

Apache License 2.0 — see [LICENSE](LICENSE).
