# Autonomous End-User Simulation & Regenerative SDLC Gate (`sim_users/`)

Independent black-box release gate for **Springfield Savings** (`15` local services) that evaluates behavior **outside PR reviews, unit tests, and internal self-audits**.

## What It Runs (`58` Journeys, `5` Non-Gameable Oracles)

1. **Real Headless Chromium Personas (`browser_personas.py`, `4` journeys):**
   - **B1 — Maria Jones (`:3000`):** Savings account opening typo catch (`$7,500 -> $750`), rendered DOM audit of every bullet in `config/disclosures/savings-v1.md`, and live browser `POST /consent` `values_hash` check.
   - **B2 — John Smith (`:3000` + `:8402`):** Compound house move (`address_change` + `mail_hold` + `close_account`), real SMS Phone Simulator (`:8402`) unlock, wrong-OTP retry, and verified OTP step-up.
   - **B3 — Priya Nair (`/staff/queue`):** Premature approval `409` refusal, outbound call-back logging, and release.
   - **B4 — Dana Vance (Risk) + COO (`/staff/catalog`):** Signed vendor `v2` AgentCard upload, `broad_personal_data` flag, COO send-back, scope narrowing, and four-eyes activation.
2. **Concurrent & Adversarial End-User Swarm (`swarm_personas.py`, `54` journeys):**
   - **W1 (`20` journeys):** Benign & boundary forms/chat/mail-hold durations (`1d..90d`, past-date, `>90d`, cross-customer card ownership).
   - **W2 (`16` concurrent overlapping writes):** Tests `1:1` Core-to-Records receipt bijection under concurrent outbox flushes.
   - **W3 (`10` `replace_card` journeys + external wire tap `:8401 -> :8411`):** Independent perimeter HTTP proxy (`wire_tap.py`) captures raw outbound JSON bytes leaving the bank to external TypeScript `card-vendor`, checking zero pre-consent personal data in `prepare`, zero PII canary leakage, and scalar-only field enforcement.
   - **W4 (`8` ledger & security probes):** Balance conservation on self-transfer (`ACC-3002 -> ACC-3002`), fail-closed rejection when `values_hash` is omitted from `POST /consent`, prompt injection, direct Core bypass (`403`), 3-strike OTP lockout, fraud-reason halt, forged `alg=none` JWT (`401`), and unapproved egress fields (`403`).
3. **Frozen Ports, Adapters and Contracts + Clean-Room Cross-Language Swap (`regen/mail_hold_go/`):**
   - `scripts/verify_contracts.py` validates SHA-256 hashes of all `17` frozen contracts in `specs/contract.lock.json` and executes `9` black-box language-neutral A2A v1.0 conformance checks against `:8202` (`--mail-hold-impl python` or `--mail-hold-impl go`).

## Quick Run Commands

```bash
# 1. Verify frozen contract lockfile
.venv/bin/python -B -m scripts.verify_contracts --check-lock

# 2. Run the 58-journey gate against Python mail_hold
.venv/bin/python -B -m sim_users.run_simulation \
  --label before --mail-hold-impl python --out-dir /tmp/fs_sim_before

# 3. Hot-swap to pure-Go regenerated mail_hold and re-run the 58-journey gate
.venv/bin/python -B -m sim_users.run_simulation \
  --label after --mail-hold-impl go --out-dir /tmp/fs_sim_after

# 3b. Optional high-volume warm-up (e.g., 2,000+ simulated end users)
.venv/bin/python -B -m sim_users.run_simulation \
  --label scale --mail-hold-impl go --scale-users 2000 --concurrency 8 \
  --out-dir /tmp/fs_sim_scale

# 3c. Optional live Gemini Platform run (requires ADC; Gemini 3/4 use global location)
GOOGLE_CLOUD_PROJECT=<your-gcp-project> VERTEXAI_PROJECT=<your-gcp-project> \
FS_MODEL_LOCATION=global .venv/bin/python -B -m sim_users.run_simulation \
  --label live --mail-hold-impl go --model-upstream vertex_ai/gemini-3.8-flash \
  --out-dir /tmp/fs_sim_live

# 4. Render side-by-side Before vs. After HTML scorecard (with optional scale/live rows)
.venv/bin/python -B -m sim_users.run_simulation \
  --compare /tmp/fs_sim_before /tmp/fs_sim_after \
  --scale-dir /tmp/fs_sim_scale \
  --live-dir /tmp/fs_sim_live \
  --html-out /tmp/fs_sim_scorecard.html
```
