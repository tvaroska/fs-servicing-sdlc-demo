# Regenerative Blueprint (`fs-servicing` — Durable Ports, Disposable Code)

This blueprint defines the clean-room regeneration workflow for **Springfield Savings** (`15` runtime services) using **Ports, Adapters and Contracts**.

## 1. Frozen Durable Contracts (`specs/contract.lock.json`)

| Contract | Path | Protects |
| :--- | :--- | :--- |
| Syntactic Wire Specs | `specs/openapi/*.json`, `specs/a2a/*.json` | HTTP & A2A v1.0 wire parity across all services |
| Mail Hold Behavioral Contract | `specs/behavior/mail_hold.behavior.yaml` | Language-neutral `:8202` specialist (`Python` or `Go`) |
| Core Ledger & Outbox Contract | `specs/behavior/core_ledger.behavior.yaml` | Concurrency 1:1 receipt bijection, balance conservation, mandatory `values_hash` |
| External Vendor Provenance Contract | `specs/behavior/egress_vendor.behavior.yaml` | Zero pre-consent personal data in `prepare`, Core-authoritative `mailing_address` |
| Rendered Browser UI Contract | `specs/behavior/ui_consent.ui.yaml` | Complete regulatory disclosure rendering in browser DOM |
| Structural AST Contract | `specs/ast.rules.yaml` | Isolation & hygiene guards |

## 2. Clean-Room Cross-Language Swap Drill (`mail_hold`: Python -> Go)

1. Verify contract lock integrity:
   ```bash
   .venv/bin/python -B -m scripts.verify_contracts --check-lock
   ```
2. Delete and regenerate `regen/mail_hold_go/main.go` strictly from `specs/behavior/mail_hold.behavior.yaml` and `specs/a2a/mail_hold.json` (zero imports from `bank/` or `specialists/`).
3. Build and test the Go stdlib binary:
   ```bash
   (cd regen/mail_hold_go && go test -v ./... && go build -o mail_hold_go .)
   ```
4. Hot-swap into the live 15-service stack and run the autonomous end-user simulation gate:
   ```bash
   .venv/bin/python -B -m sim_users.run_simulation --mail-hold-impl go --out-dir /tmp/sim_after
   ```
