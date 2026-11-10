# DECISIONS.md — Architecture Decision Records (`fs-servicing`)

## ADR-001: Catalog-Driven Discovery & Uniform A2A v1.0 Transport
- **Status:** Accepted (refined by `ADR-008` and `ADR-010`)
- **Context:** Banking servicing spans multiple workflows built by internal contractors and third-party vendors. Hardcoding URLs, schemas, and custom REST payloads in the orchestrator and web UI couples every release across teams.
- **Decision:** Every specialist and vendor agent speaks **A2A Protocol v1.0** (`SendMessage` JSON-RPC with `A2A-Version: 1.0` and `/.well-known/agent-card.json` discovery, keeping `enable_v0_3_compat=True`). Instead of ephemeral in-memory heartbeats, `scripts/register_agents.py` registers internal agents at deploy time with pinned 64-hex SHA-256 image digests and `bank.control_plane` (`:8000`) persists the governed catalog on `StorageBackend`. Both the Orchestrator's dynamic tools (`ServicingToolset`) and the UI's Service Forms are synthesized from approved catalog cards.
- **Consequences:** Adding or updating a workflow requires no changes to `bank.channel`, `bank.orchestrator`, or `ui/`, while unapproved or modified cards return to `pending` until reviewed (`G4`).

## ADR-002: Genuine Framework Variability Behind One Servicing Contract
- **Status:** Accepted
- **Context:** Real banks inherit different stacks from contractors, onboarding teams, and external processors; using identical state graphs for every workflow hides real integration friction.
- **Decision:** Build each specialist with the tool that fits its job while sharing one A2A v1.0 servicing contract:
  - **Orchestrator** (`:8100`) & **Address Change** (`:8201`): **Google ADK** `LlmAgent` on `gemini-3.8-flash` (or `scripted/fs-default` offline) for multi-turn clarification.
  - **Mail Hold** (`:8202`): **Plain Python** deterministic rules (`1–90` days, refusing past start dates) — simple rules do not need an agent framework.
  - **Open Account** (`:8203`): **LangGraph** `StateGraph` + `InMemorySaver` (`eligibility -> sanctions -> disclosure -> verify_token -> fund -> open -> receipt`) with checkpoint resume (`await graph.ainvoke(None, config)`).
  - **Close Account** (`:8204`): **Google ADK** `Workflow` + `FunctionNode` (`verify_token -> transfer_balance -> close_account -> cancel_debit_card`) with automatic transfer reversal compensation.
  - **Card Services Vendor** (`:8401`): **TypeScript** (`@a2a-js/sdk` + `jose`, zero shared code with `bank/`), running outside the bank perimeter.
- **Consequences:** Proves polyglot Python + TypeScript A2A v1.0 interoperability under identical identity, approval, egress, and audit controls.

## ADR-003: Two-Phase Address Enrichment & Exact-Match Customer Confirmation
- **Status:** Accepted
- **Context:** Customers submit incomplete or misspelled addresses (e.g., `"742 Evrgreen Ter, Springfeld"` without state or ZIP). Silently mutating banking records risks misrouting mail, while rejecting outright forces repetitive re-entry.
- **Decision:** `specialists/address_change` validates and standardizes addresses via `FixtureVerifier` (offline) or `UspsVerifier` (`https://apis.usps.com` via `bank.egress`, enforcing `(city & state) | zip_code` locally first), asks unit/apartment and PO-Box replacement follow-ups, and binds the standardized address into the exact values signed by the customer's consent + 6-digit OTP approval token. Once executed, a security confirmation letter is sent to the previous address and email on file.
- **Consequences:** Catches typos early while guaranteeing cryptographic consent to the exact standardized address before persistence.

## ADR-004: Declarative Risk-Tiered Sign-Off (`config/policy.yaml`) & Form Zero-Model Path
- **Status:** Accepted (expanded in Pass B–F)
- **Context:** Protective actions like freezing a lost card must run immediately, whereas moving money or changing an address requires step-up authentication or operations call-back review. Meanwhile, structured form submissions do not need an LLM to parse intent.
- **Decision:** Centralize sign-off rules in `config/policy.yaml` evaluated fail-closed by `bank.control_plane` (any action absent from `policy.yaml` is refused at catalog registration and stopped at policy evaluation):
  - `freeze_card` & `mail_hold`: run immediately (`none`), with `0` model calls when submitted from the Services form tab.
  - `replace_card`: requires customer consent + 6-digit OTP (`consent + otp`). Shipping a replacement card to an address carries physical delivery risk, so it uses the same step-up rule as `address_change`.
  - `address_change`: requires customer consent + 6-digit OTP (`consent + otp`).
  - `open_account`: requires customer consent after showing `savings-v1` disclosure, plus staff review at `>= $25,000`; screens the customer's name on file in Core against `config/sanctions.yaml` (`sanctions_review` stop with neutral customer wording).
  - `close_account`: requires consent + OTP (reusing a verified OTP from the same request within 10 minutes), plus Priya's staff approval and logged `reached` call-back when Core `balance >= $1,000` or Core `address_changed_days < 30`; `reason="fraud"` halts execution and opens a `fraud_case`.
- **Consequences:** Simple requests stay fast and zero-model on forms, while high-consequence requests enforce proportional human-in-the-loop and human-error safeguards (`G2`, `G3`).

## ADR-005: Public Showcase Air Gap & Synthetic Fixtures
- **Status:** Accepted
- **Context:** As a reusable reference architecture, the repository must be safe to clone, test 100% offline, and publish externally without leaking personal data, internal infrastructure paths, or cloud credentials.
- **Decision:** Enforce synthetic-only fixtures (`742 Evergreen Ter, Springfield, IL 62704`, `CUST001..CUST003`, `example.com`), `.env.example` templates only, runtime key generation (`scripts/gen_keys.py` writing untracked `0600` keys to `secrets/`), Cloud Build CI (`cloudbuild.yaml`, zero `.github/workflows/`), `GM3` Light semantic UI tokens ([`.stitch/DESIGN.md`](.stitch/DESIGN.md)), public `"Gemini platform"` / `gemini-3.8-flash` naming, and automated checks in `tests/test_repo_hygiene.py`.
- **Consequences:** Every commit stays clean, self-contained, and portable across local workstations and CI.

## ADR-006: Model Gateway and Thought-Signature Spike Result (One OpenAI-Compatible Path)
- **Date:** 2026-11-08 (revised in Pass E2–E3) — **Status:** Accepted
- **Context:** Gemini 3+ thinking models require assistant `tool_calls` replayed in multi-step tool chains and multi-turn conversations to preserve `thought_signature` (`extra_content.google.thought_signature` and `provider_specific_fields.thought_signature`).
- **Decision:** Enforce **one model path** (`build_litellm_model(agent_name)` -> `LiteLlm(model="openai/fs-default")` -> `model-gateway:4000/v1`) in every mode, pinning `google-adk>=2.14.0` and `litellm[proxy]==1.97.0` (`extra = "gateway"`) in `uv.lock` and `model_gateway/Dockerfile`. Both `orchestrator` and `address_change` hold distinct keys in `secrets/model_keys.yaml` and always call `model-gateway` over HTTP. `model_gateway` runs the real LiteLLM proxy (`litellm --config model_gateway/config.yaml`), enforces per-agent key & revocation checks (`custom_auth.py`), masks PANs, raw account IDs, and `CUST*` identifiers before outbound calls (`masking.py`), logs every call to `bank.records` (`records_logger.py`), and registers `scripted/fs-default` (`litellm_provider.py` reading `config/scripted_model/*.yaml`) as its offline upstream.
- **Consequences:** There is zero runtime branch between offline and live execution: prompts are masked and logged by the real proxy in every test, local run, and container, `records` stamps `model_alias` and `model_upstream` from the gateway's `model_calls` log, and switching between `scripted/fs-default` and `vertex_ai/gemini-3.8-flash` on the Gemini platform is a single gateway setting (`FS_MODEL_UPSTREAM`).

## ADR-007: Outbound Egress Guard (`bank/egress`) and Why There Is No Internal Agent Gateway
- **Date:** 2026-11-09 — **Status:** Accepted
- **Context:** Third-party calls (the external TypeScript card vendor, out-of-band SMS carrier simulator, and USPS Addresses v3) leave the bank's trust boundary. Conversely, inside the bank only `bank.orchestrator` calls specialists in a strict hub-and-spoke topology (no agent-to-agent mesh).
- **Decision:**
  1. Place `bank/egress` (`:8030`) as the sole HTTP door to external vendors, the phone simulator (`:8402`), and USPS (`config/egress.yaml`). Before forwarding an A2A call to a vendor, `bank.egress` verifies caller `x-fs-egress-key` against route-scoped destination allowlists, confirms the vendor is `approved` and unsuspended in `bank.control_plane`, refuses (`403` `scope_violation` + `blocked_attempt`) if any argument falls outside `approved_scopes[skill]`, strips all `fs.*` metadata, replaces internal request/trace IDs with an opaque `vcall_<ulid>`, attaches the vendor credential, and logs field names (never values) to `POST /outside-calls`.
  2. Omit a separate internal agent gateway. Catalog status/scope checks run in the orchestrator's deterministic dispatcher, authorization and `(jti, step)` idempotency are enforced at `bank.core` (the system of record), per-specialist `internal: true` networks block lateral traffic, and `auditor_check.py` reconciles `agent_outbound` against `agent_inbound`.
- **Consequences:** Keeps the architecture honest and minimal for hub-and-spoke servicing (`G7`), while documenting Google Cloud Agent Gateway (`agentgateway`) as the scale-up path when multiple callers or external MCP tool meshes are introduced.

## ADR-008: Servicing Protocol v1 (`prepare -> approve -> execute`), Approval Tokens, and ADK 2.14 Verification
- **Date:** 2026-11-08 — **Status:** Accepted
- **Context:** Regulated servicing needs one uniform approval lifecycle across ADK, LangGraph, plain Python, and TypeScript agents without coupling approvals to framework-specific interrupts.
- **Decision:** Standardize on Servicing Protocol v1 (`prepare -> approve -> execute`) where `ServicingPayload` (`mode`, `skill`, `values`) rides in an A2A `DataPart` alongside request-level `SendMessageRequest.metadata` (`fs.identity`, `fs.approval`, `fs.request_id`, `fs.conversation_id`) and is served by `ServicingAgentExecutor` (`bank/common/a2a_server.py`). `bank.control_plane` issues single-use Ed25519 JWS approval tokens (`x-fs-approval` / `fs.approval`, `vals` = SHA-256 of canonical exact parameters), and `bank.core` enforces `(jti, step)` idempotency via `x-fs-idempotency-step`. For `google-adk 2.14.0`:
  1. `ServicingAgentExecutor` passes `Runner(node=target, auto_create_session=True)` so both `LlmAgent` and `Workflow` (`BaseNode`) run uniformly with `state_delta`.
  2. Upstream `FunctionNode`s in `close_account` explicitly write shared outputs to `ctx.state[...]` because `parameter_binding="state"` reads `ctx.state` rather than `Event.output`.
  3. Custom `ServicingAgentExecutor` avoids `to_a2a()` `DataPart` blob wrapping and dropped `Event.output` payloads.
- **Consequences:** Retries after partial failures (`open_account` checkpoint resume, `close_account` transfer compensation) execute safely without double-moving money.

## ADR-009: Separate Append-Only Signed and Hash-Chained Records Service (`bank/records`)
- **Date:** 2026-11-08 — **Status:** Accepted (hardened in Pass E1–E3)
- **Context:** If the service making policy and catalog approvals (`bank.control_plane`) also owns the audit store, a bug or administrator in the control plane could rewrite historical decisions.
- **Decision:** Run `bank/records` (`:8010`) as an independent append-only service with zero `PUT`, `PATCH`, or `DELETE` routes. `bank/records` binds `actor` to the authenticated caller, sets `at` server-side, pseudonymizes customer IDs with `secrets/customer_hmac.key` (`0600`, no default key), chains `events` (`seq`, `at`, `request_id`, `conversation_id`, `trace_id`, `type`, `actor`, `data`, `versions`, `prev_hash`) with `prev_hash` (`SHA-256` canonical JSON), signs rows across all seven tables (`events`, `model_calls`, `outside_calls`, `agent_outbound`, `agent_inbound`, `notices`, and `retention_purges`) with `secrets/records_signing.ed25519`, stamps `policy_sha`, `model_alias`, `model_upstream`, `agent_cards`, and `image_digests`, and uses a separate `anchor-writer` process (`secrets/anchor_writer.ed25519`) to append `{seq, hash, sig, anchor_sig, anchored_at}` to `data/anchors/anchors.log` (mounted read-only in `records`). Raw prompts are restricted to `risk` and `auditor` roles and purged after 90 days using server time (`prompt_hash` preserved so row signatures continue to verify).
- **Consequences:** Any post-hoc row edit in any table or chain rewrite fails Ed25519 signature verification or diverges from `anchors.log`, caught independently by `GET /verify` and `scripts/auditor_check.py` (`G5`).

## ADR-010: Servicing Agent-Card Extension (`ext/servicing/v1`) & Dual-Approver Catalog Governance
- **Date:** 2026-11-08 — **Status:** Accepted
- **Context:** Standard A2A `AgentCard` objects describe skills and transport endpoints, while bank governance requires per-skill JSON input schemas, personal-data scopes (`data_scope`), risk tier, cryptographic vendor provenance, and four-eyes change control.
- **Decision:** Embed `AgentExtension(uri="https://github.com/tvaroska/fs-servicing/ext/servicing/v1", required=True, params=...)` inside `AgentCard.capabilities.extensions` and verify external vendor cards with RFC 7515 Ed25519 flattened JWS (`AgentCardSignature`) against `config/vendors.yaml`. Initial deployment verifies a deployer-signed baseline manifest (`deployer.ed25519`, recorded as `catalog_baseline_approved`), while runtime catalog activation requires two distinct staff roles (`dana` in `risk` sets per-skill scopes; `coo` gives second approval, seeing an automatic `broad_personal_data` warning if personal data is granted across multiple skills). Any changed `card_sha` or `image_digest` resets status to `pending`.
- **Consequences:** Eliminates non-standard top-level card fields, catches over-broad data sharing before activation, and provides an immediate suspension kill switch (`G4`).

## ADR-011: Per-Specialist Internal Docker Network Zones & Least-Privilege Secret Mounts
- **Date:** 2026-11-09 — **Status:** Accepted
- **Context:** Application-level allowlists alone do not stop a compromised specialist container from calling sibling agents, reaching the control plane, or exfiltrating data directly to the internet.
- **Decision:** Partition `docker-compose.yaml` into 7 networks where every internal zone (`front`, `core`, `sp_address`, `sp_mailhold`, `sp_open`, `sp_close`) sets `internal: true`, leaving `internet` attached only to `ui`, `model-gateway`, `egress`, external `card-vendor`, and external `phone-simulator`. Each specialist sits solely on its own `sp_*` bridge (reachable by `orchestrator`, `records`, and `core`, plus `model-gateway` and `egress` for `sp_address` only) and mounts only `./secrets/services/<specialist>.yaml` plus `.ed25519.pub` verification keys (never `./secrets` as a directory or any `.ed25519` private key).
- **Consequences:** Enforces network-layer containment verified both statically (`test_compose_networks_v1_and_ui_bff_hygiene`, `test_compose_secret_mounts_least_privilege`) and dynamically in Cloud Build (`scripts/compose_e2e_check.py --docker-exec`).

## ADR-012: Single Typed HTTP Client Boundary & Fail-Closed Service Controls
- **Date:** 2026-11-09 — **Status:** Accepted
- **Context:** Earlier passes let callers (`bank.orchestrator`, `bank.channel`, `bank.control_plane`, `bank.core`, `bank.egress`, specialists, and `model_gateway`) choose between an in-process `*Store` reference, an injected HTTP client, or an ad-hoc URL. Tests ran the in-process store branches while Docker ran the HTTP branches, hiding fail-open HTTP defects.
- **Decision:** Delete all cross-service `*_store` and ad-hoc URL branches and route every service-to-service call through one typed client per target in `bank/common/clients/` (`ControlPlaneClient`, `RecordsClient`, `CoreClient`, `EgressClient`, `A2AClient`), each wrapping a pooled `httpx.AsyncClient` that raises `ServiceClientError` on any non-2xx or network error and validates Pydantic boundary models. Scenarios and unit suites inject `httpx.ASGITransport` clients wired to the real FastAPI/Starlette apps across both `memory` and `sqlite` backends (with `StorageBackend.transaction()` for atomic multi-row updates).
- **Consequences:** Every test exercises the exact serialization, authentication headers, role allowlists, and fail-closed error handling that run in production containers.
