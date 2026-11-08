# Build Plan & Pass Tracker

Execution tracker for the Springfield Savings governed servicing rebuild. See [Story](../design/story.md) for the narrative specification, [Build Plan](../design/build-plan.md) for contracts and architecture, and [DECISIONS.md](../DECISIONS.md) for architectural decision records (`ADR-001` through `ADR-006`).

## Pass Overview

| Pass | Scope | Status |
| :--- | :--- | :--- |
| **Day-1 Spike** | Verify ADK `LiteLlm` → LiteLLM proxy → Gemini thought-signature preservation across a 3-step tool chain and follow-up turn; record `ADR-006` | **Complete** |
| **Pass A** | Regression harness (`P1–P10`, `C1–C2`), durable validation fixes (`P6`, `P7`, `C1`), dependency lockfile (`uv.lock`), full Ruff (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`) + `mypy`, dead-code cleanup | **Complete** |
| **Pass B** | Core spine (`bank/{common,records,core,control_plane,egress,orchestrator,channel}`) + Use Case 3 ("I'm moving" compound request: Address Change + Mail Hold + Close Account) end-to-end; all `P1–P10` & `C1–C2` tests green | **Next** |
| **Pass C** | Use Case 1 (TypeScript vendor Card Freeze over egress guard), Use Case 2 (multi-turn Open Savings Account with sanctions & disclosure), and catalog governance (dual sign-off + kill switch) | **Planned** |
| **Pass D** | Trust & human-error scenes, auditor's `check_records.py` completeness & tamper check, consolidated documentation, and scripted Playwright screenshot regeneration | **Planned** |

---

## Detailed Exit Criteria (Build Plan §8)

### Day-1 Spike — Model Gateway & Thought Signatures (`Complete`)

- [x] Run `scripts/spike_thought_signatures.py`: ADK `LiteLlm` → LiteLLM proxy → live `gemini-3.8-flash` on the Gemini platform with a 3-step tool chain in Turn 1 and a follow-up Turn 2.
- [x] Confirm whether Gemini 3.x `thought_signature` tokens survive the OpenAI-compatible path (`provider_specific_fields.thought_signature` / `extra_content.google.thought_signature`) without HTTP `400 INVALID_ARGUMENT`.
- [x] Record the result and selected gateway path as `ADR-006` in [DECISIONS.md](../DECISIONS.md) (`OpenAI-compatible path`).

### Pass A — Regression Harness & Hygiene (`Complete`)

- [x] Port the review probe into `tests/regression/_probe_reference.py` and implement `tests/regression/test_review_defects.py` with one test per row of the `P1–P10` / `C1–C2` table in [Build Plan §7](../design/build-plan.md).
- [x] Apply fixes that survive the redesign:
  - `Decimal` money on `Account.balance` and `new_account` validation, refusing `NaN`, `Infinity`, negative values, and booleans (`P7` passing).
  - Default `USPS_BASE_URL` to `https://apis.usps.com` and refuse street-only lookups locally before any HTTP call unless `(city and state) or zip_code` is present (`C1` passing).
  - Verify account existence and customer ownership against `config/customers.yaml` in `close_account` (`P6` passing).
- [x] Mark `P1–P5`, `P8–P10`, and `C2` with `@pytest.mark.xfail(strict=True, reason="... Fixed in Pass B.")`.
- [x] Update `pyproject.toml` and `ui/package.json`, commit `uv.lock`, enable full Ruff (`E,W,F,I,B,C4,UP,S,BLE,ANN,RUF`) and `mypy`, and remove dead `storage.py`, `adapters/`, and hollow storage-only tests while keeping `docs/images/*.png` until Pass D.
- [x] Update the status table in [README.md](../README.md) so readers see what is implemented vs. scheduled for Pass B–D.

### Pass B — Spine + Use Case 3 ("I'm Moving" Compound Request) (`Next`)

- [ ] Build `bank/common` (`jws.py`, `canonical.py`, `handles.py`, `db.py`, `a2a_Adapter.py`, `models.py`).
- [ ] Build `bank/records` (`:8010`, append-only signed & hash-chained ledger with daily anchor files, no `PUT`/`PATCH`/`DELETE`).
- [ ] Build `bank/core` (`:8020`, customers, accounts, cards, 6-digit one-time codes with 3-attempt lockout, idempotent `(jti, step)` execution, local JWS verification).
- [ ] Build `bank/control_plane` (`:8000`, active/pending/suspended catalog, approval queue, call-back log, single-use approval token issuance).
- [ ] Build `bank/egress` (`:8030`, outbound allowlist, USPS fake/live forwarder, vendor card-token-only payload validator).
- [ ] Build `model_gateway` (`:4000`, LiteLLM config + `hooks.py` for per-agent keys, PAN/account masking, `scripted` offline provider, and record posting).
- [ ] Rebuild `specialists/address_change` (`:8201`, ADK `LlmAgent`), `specialists/mail_hold` (`:8202`, plain Python), and `specialists/close_account` (`:8204`, ADK `SequentialAgent`: `transfer_balance` → `close_account` → `cancel_debit_card`).
- [ ] Build `bank/orchestrator` (`:8100`, `plan_order` step queue, account handle substitution, 10-minute step-up reuse window) and `bank/channel` (`:8300`, Ed25519 identity token verification, conversation persistence).
- [ ] Remove `@pytest.mark.xfail` from `P1–P5`, `P8–P10`, and `C2` in `tests/regression/test_review_defects.py`; all 12 regression tests and `tests/scenarios/test_uc3_moving.py` pass offline.

### Pass C — Use Case 1, Use Case 2 & Catalog Governance (`Planned`)

- [ ] Build `vendor/card_services` (`:8205`, TypeScript + `@a2a-js/sdk` + Express, signed Agent Cards v1.0 and v2.0).
- [ ] Rebuild `specialists/open_account` (`:8203`, LangGraph `StateGraph`: `check_eligibility` → `screen_sanctions` → `verify_funding` → `open_account`, `MemorySaver` checkpointer, `$25,000` staff-review threshold).
- [ ] Add catalog governance to `bank/control_plane` (Ed25519 signature check on uploaded Agent Cards, `broad_personal_data` flag, second-approver rule, kill switch turning in-flight calls into `agent_suspended` handoffs).
- [ ] Update `ui/` with Next.js BFF login (`jose` + `bcryptjs`) and the three-pane staff console (Priya's Approvals, Handoffs, and Dana's Agent Catalog).
- [ ] `tests/scenarios/test_uc1_card_freeze.py`, `tests/scenarios/test_uc2_open_savings.py`, and `tests/scenarios/test_scene_b_vendor_v2.py` pass offline.

### Pass D — Trust Scenes, Auditor Check, Docs & Screenshots (`Planned`)

- [ ] Implement `scripts/check_records.py` (chain & signature verification, anchor check, model call reconciliation, approval token cross-check, egress check) and `tests/scenarios/test_scene_a_attack.py` + `tests/scenarios/test_scene_d_audit.py`.
- [ ] Consolidate `docs/` into four focused documents (`docs/architecture.md`, `docs/demo-guide.md`, `docs/adding-agents.md`, `docs/roadmap.md`) and update `cloudbuild.yaml` (`ruff`, `mypy`, `pytest`, `vendor/card_services` build/test, `ui` lint/build).
- [ ] Regenerate `docs/images/*.png` from the live app via Playwright (`scripts/capture_screenshots.py`) and verify zero hygiene or link errors.
