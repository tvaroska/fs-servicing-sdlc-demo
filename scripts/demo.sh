#!/usr/bin/env bash
# Launch the full Docker Compose stack (with isolated internal networks, LiteLLM model
# gateway, and TypeScript card vendor) and seed baseline catalog approvals.
#
# Usage:
#   bash scripts/demo.sh            # start stack & register catalog
#   bash scripts/demo.sh --verify   # start stack, run E2E + network bypass + auditor_check, tear down

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

VERIFY_ONLY=0
if [ "${1:-}" = "--verify" ]; then
    VERIFY_ONLY=1
    trap 'docker compose down -v' EXIT
fi

if [ ! -f "$PROJECT_DIR/secrets/service_keys.yaml" ]; then
    echo "Generating fresh random Ed25519 keypairs and scoped service bundles..."
    uv run python -m scripts.gen_keys
fi

echo "Building and starting Docker Compose stack..."
docker compose up -d --build --wait

if [ "$VERIFY_ONLY" -eq 1 ]; then
    echo "Running end-to-end verification, network-bypass checks, and auditor_check..."
    uv run python -m scripts.compose_e2e_check --docker-exec
else
    echo "Seeding baseline Dana/COO catalog approvals (internal specialists + card-vendor)..."
    uv run python -m scripts.register_agents \
        --control-plane-url "http://localhost:8000" \
        --docker \
        --seed-approvals \
        --vendor-url "http://localhost:8401"
    echo ""
    echo "Springfield Savings demo stack is live:"
    echo "  Web UI & Staff Console : http://localhost:3000"
    echo "  Auditor Check CLI      : uv run python -m scripts.auditor_check"
    echo "  Stop stack             : docker compose down -v"
fi
