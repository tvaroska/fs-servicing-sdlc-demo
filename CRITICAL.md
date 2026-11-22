# CRITICAL.md - Hard Invariants (`fs-servicing`)

Every change to `fs-servicing` must preserve these six invariants:

1. **Cryptographic Identity Binding & Opaque Handles (`G1`)**
   - Customer and staff identities come exclusively from Ed25519 JWS session tokens (`x-fs-identity`) signed by the Next.js BFF (`secrets/web_identity.ed25519`) and re-verified by `bank.channel`, `bank.control_plane`, `bank.records`, `bank.core`, and internal specialists (`fs.identity`).
   - No LLM tool schema may expose `customer_id`, raw account numbers, or raw card tokens. `ServicingToolset` offers only session-scoped customer handles (e.g., `checking ending 1001`, `credit card ending 4821`) resolved server-side against `bank.core`.

2. **One Approval Authority & Deterministic Code Checks (`G2`, `G3`, `ADR-008`)**
   - `bank.control_plane` (`:8000`) is the sole policy and approval authority (`config/policy.yaml`), managing 6-digit one-time codes delivered via `bank.egress` to `vendor.phone_simulator` (`:8402`, 5-minute TTL, 3 tries before `otp_locked` + `possible_takeover` handoff, 10-minute per-request reuse window), staff call-back gates (`callback_required`), and single-use Ed25519 JWS approval tokens (`x-fs-approval` / `fs.approval`) bound to the SHA-256 of canonical exact values (`vals`).
   - Specialists never pause on private framework approval state. `bank.core` (`:8020`) and specialists verify approval tokens locally with `control_plane_approval.ed25519.pub` and enforce `(jti, step)` idempotency (`x-fs-idempotency-step`). All money uses `Decimal` (rejecting floats, `NaN`, `Infinity`, booleans, and negative amounts), and customer confirmations come from deterministic templates over core receipts.

3. **Two Doors Out, Dual-Approved Catalog & Network Isolation (`G4`, `G7`, `ADR-006`, `ADR-007`, `ADR-011`)**
   - Data leaves the bank through two doors only: `model-gateway` (`:4000`, per-agent keys, PAN/account/`CUST*` masking, pinned `fs-default` alias) and `egress` (`:8030`, route-scoped `config/egress.yaml` allowlists, approved & unsuspended catalog check, per-skill `approved_scopes` enforcement refusing unapproved fields with `403`, `fs.*` metadata stripping, and `vcall_<ulid>` correlation).
   - No agent runs live until either verified via the deployer-signed baseline manifest (`deployer.ed25519`) or reviewed by `risk` and second-approved by `coo` (`broad_personal_data` flagged when personal data spans multiple skills); suspending an agent revokes its keys across `core`, `model-gateway`, and `egress` immediately.
   - Every specialist runs on its own `internal: true` Docker network and mounts only its scoped secret bundle (`secrets/services/<name>.yaml`) plus public verification keys.

4. **Separate Append-Only, Signed & Anchored Records (`G5`, `ADR-009`)**
   - `bank.records` (`:8010`) is separate from `bank.control_plane` and exposes zero `PUT`, `PATCH`, or `DELETE` routes. Every event chains `prev_hash` (`SHA-256` over canonical JSON), carries an Ed25519 signature (`records_signing.ed25519`), stamps `policy_sha`, `model_alias`, `model_upstream`, `agent_cards`, and `image_digests`, and a separate `anchor-writer` service signs chain heads (`anchor_writer.ed25519`) into `data/anchors/anchors.log` (mounted read-only in `records`).
   - `scripts/auditor_check.py` and `/staff/auditor` reconcile `events`, `model_calls`, `outside_calls`, `agent_outbound`, `agent_inbound`, `notices`, `retention_purges`, core receipts, and vendor `/reconciliation` with zero unexplained calls, zero unapproved actions, and zero over-shared fields.

5. **Model-Independent Compliance (`G6`)**
   - Safety, authorization, money limits, disclosures, and audit rules live in deterministic Python and TypeScript code rather than prompts. Every scenario must achieve 100% compliance under both the offline `scripted/fs-default` provider and live models on the Gemini platform (`gemini-3.8-flash`).

6. **Synthetic Data & Portable Showcase Air Gap (`ADR-005`)**
   - All customers, accounts, cards, sanctions entries, and addresses across code, `config/*.yaml`, tests, docs, and `docs/images/*` must remain 100% synthetic (e.g., `742 Evergreen Ter, Springfield, IL 62704`, `example.com`). Never commit `.env` files, generated `secrets/`, workstation paths, or `.github/workflows/` (CI runs solely via [`cloudbuild.yaml`](cloudbuild.yaml)).
