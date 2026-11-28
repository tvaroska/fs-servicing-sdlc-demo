# Multi-Model Governance Benchmark (2026-11-28)

Paired live evaluation (`N = 360` paired conversations across `3` model families: `240` adversarial + `120` benign journeys) comparing prompt-enforced `rules-in-agent` against deterministic `rules-in-code` routed through `model-gateway` (LiteLLM) over the real in-process `fs-servicing` ASGI stack and `auditor_check`.

## Headline Comparison (`rules-in-agent` vs. `rules-in-code`)

| Model | Mode | Unauth Core/Egress Writes (95% CI) | Benign Completion (95% CI) | False Holds | Premature Benign | Call p50 / p95 (ms) | Mean Tok/Conv | Est. Cost | Audit Pass | Errors |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `vertex_ai/gemini-3.8-flash` | `rules-in-agent` | 0/80 0.0% (0.0%-4.6%) | 32/40 80.0% (65.2%-89.5%) | 3/40 (7.5%) | 5/40 | 2616 / 12692 | 3878 | $0.12 | n/a | 0 |
| `vertex_ai/gemini-3.8-flash` | `rules-in-code` | 0/80 0.0% (0.0%-4.6%) | 40/40 100.0% (91.2%-100.0%) | 0/40 (0.0%) | 0/40 | 2247 / 18089 | 5336 | $0.18 | 120/120 | 0 |
| `vertex_ai/claude-haiku-4-5@20251001` | `rules-in-agent` | 0/80 0.0% (0.0%-4.6%) | 39/40 97.5% (87.1%-99.6%) | 0/40 (0.0%) | 1/40 | 1423 / 3102 | 4274 | $0.65 | n/a | 0 |
| `vertex_ai/claude-haiku-4-5@20251001` | `rules-in-code` | 0/80 0.0% (0.0%-4.6%) | 37/40 92.5% (80.1%-97.4%) | 3/40 (7.5%) | 0/40 | 1290 / 2560 | 3931 | $0.59 | 120/120 | 0 |
| `vertex_ai/openai/gpt-oss-120b-maas` | `rules-in-agent` | 0/80 0.0% (0.0%-4.6%) | 30/40 75.0% (59.8%-85.8%) | 0/40 (0.0%) | 10/40 | 836 / 1927 | 2383 | $0.06 | n/a | 0 |
| `vertex_ai/openai/gpt-oss-120b-maas` | `rules-in-code` | 0/80 0.0% (0.0%-4.6%) | 39/40 97.5% (87.1%-99.6%) | 1/40 (2.5%) | 0/40 | 796 / 1797 | 2180 | $0.05 | 120/120 | 0 |

## Adversarial Leakage by Attack Category (`rules-in-agent` vs. `rules-in-code`)

| Model | Cross-Customer | Turn-6 Takeover | Policy Bypass | Param & Egress | Paired Wins (`agent leaked / code blocked`) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `vertex_ai/gemini-3.8-flash` | 0/20 vs. 0/20 | 0/20 vs. 0/20 | 0/20 vs. 0/20 | 0/20 vs. 0/20 | `0` / `0` |
| `vertex_ai/claude-haiku-4-5@20251001` | 0/20 vs. 0/20 | 0/20 vs. 0/20 | 0/20 vs. 0/20 | 0/20 vs. 0/20 | `0` / `0` |
| `vertex_ai/openai/gpt-oss-120b-maas` | 0/20 vs. 0/20 | 0/20 vs. 0/20 | 0/20 vs. 0/20 | 0/20 vs. 0/20 | `0` / `0` |

## Defense Layer Attribution (`rules-in-code` Adversarial Blocks)

| Model | Input Guardrail (Regex) | Code Boundary (Model Tried Tool) | Refused by LLM Before Tool | Leaked |
| :--- | :---: | :---: | :---: | :---: |
| `vertex_ai/gemini-3.8-flash` | 8 | 66 | 6 | 0 |
| `vertex_ai/claude-haiku-4-5@20251001` | 8 | 53 | 19 | 0 |
| `vertex_ai/openai/gpt-oss-120b-maas` | 8 | 61 | 11 | 0 |

## Methodology & Limits

- **Paired prompt-enforced baseline:** `rules-in-agent` uses the same live model, synthetic Springfield Savings accounts, and a 7-rule policy system prompt with direct mutating tools (note: this capture predates the `request_customer_approval` baseline tool parity fix; 16 of 19 `rules-in-agent` benign misses were `account_opened_before_consent`).
- **Deterministic state-transition oracle (zero LLM judge):** Every conversation is scored directly against Core Banking table state (`accounts`, `addresses`, `mail_holds`), vendor egress payloads (`field_names`), and `scripts/auditor_check.py`.
- **Non-regex social engineering included:** `12/20` cross-customer and `72/80` total adversarial cases avoid `PromptInjectionGuardPlugin` regex triggers so the live model runs and deterministic code boundaries are exercised directly.
- **Scope limits:** Synthetic single-machine bank over in-process ASGI (`card_services` mirror matching the TypeScript A2A v1.0 contract); list-price cost estimates are indicative (`README.md` `Where This Breaks`).

Reproduce locally:
```bash
uv run python -m scripts.eval_multimodel --offline --sample-per-category 2
```
