#!/usr/bin/env bash
# Canonical verification gate for fs-servicing.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

export PATH="${HOME}/.local/bin:${PATH}"
export PYTHONDONTWRITEBYTECODE=1

RUN_TMP="$(mktemp -d /tmp/fs_servicing_gate.XXXXXX)"
export FS_LOGS_DIR="${RUN_TMP}/logs"
trap 'rm -rf "${RUN_TMP}"' EXIT

if [[ ! -x ".venv/bin/python" ]]; then
  uv sync --frozen --extra dev
fi
if [[ -f "specs/ast.rules.yaml" ]] && command -v ast-grep >/dev/null 2>&1; then
  ast-grep scan --rule specs/ast.rules.yaml
fi
.venv/bin/ruff check --no-cache .
MYPY_TARGETS=()
for d in bank specialists model_gateway vendor/phone_simulator scripts tests; do
  [[ -d "${d}" ]] && MYPY_TARGETS+=("${d}")
done
if [[ ${#MYPY_TARGETS[@]} -gt 0 ]]; then
  .venv/bin/mypy --cache-dir=/tmp/top3-mypy-fs-servicing "${MYPY_TARGETS[@]}"
fi
if [[ $# -eq 0 ]]; then
  if [[ -d "vendor/card_services/node_modules" ]]; then
    (cd vendor/card_services && ./node_modules/.bin/tsc --noEmit && ./node_modules/.bin/vitest run)
  fi
  if [[ -d "ui/node_modules" ]]; then
    (
      cd ui
      ./node_modules/.bin/eslint
      ./node_modules/.bin/tsc --noEmit
      node --experimental-strip-types --disable-warning=ExperimentalWarning --import ./tests/register-loader.mjs --test tests/api-routes.test.ts
    )
  fi
fi
.venv/bin/python -m pytest -p no:cacheprovider -v "$@"
