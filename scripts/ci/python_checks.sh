#!/usr/bin/env bash
set -euo pipefail

export PATH="/workspace/.ci-bin:$PATH"
node --version

uv sync --locked --extra dev --extra gateway
mkdir -p /workspace/.ci-bin
UV_TOOL_BIN_DIR=/workspace/.ci-bin uv tool install --force "ast-grep-cli>=0.35"
ast-grep scan --rule /workspace/specs/ast.rules.yaml
/workspace/.venv/bin/ruff check --no-cache .
/workspace/.venv/bin/mypy bank specialists model_gateway vendor/phone_simulator scripts tests

# Enforce that TypeScript<->Python card vendor contract tests run unskipped
CONTRACT_OUT=$(/workspace/.venv/bin/pytest -p no:cacheprovider -v -rs tests/contracts/test_card_vendor_contract.py)
echo "$CONTRACT_OUT"
echo "$CONTRACT_OUT" | grep -q "2 passed"
if echo "$CONTRACT_OUT" | grep -qi "skipped"; then
  echo "ERROR: test_card_vendor_contract.py unexpectedly skipped in CI!"
  exit 1
fi

FULL_OUT=$(/workspace/.venv/bin/pytest -p no:cacheprovider -v -rs)
echo "$FULL_OUT"
if echo "$FULL_OUT" | grep -E "[0-9]+ skipped"; then
  echo "ERROR: Full pytest suite reported skipped tests in CI!"
  exit 1
fi
rm -rf /workspace/.ci-bin /workspace/.venv
