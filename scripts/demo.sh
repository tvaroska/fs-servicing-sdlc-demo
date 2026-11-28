#!/usr/bin/env bash
# Launch the full Docker Compose stack (with isolated internal networks, LiteLLM model
# gateway, and TypeScript card vendor) and seed baseline catalog approvals via the
# `tools` profile container.
#
# Usage:
#   bash scripts/demo.sh            # start stack & register catalog via `tools` profile
#   bash scripts/demo.sh --verify   # start stack, run E2E + network bypass + auditor_check, tear down

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

VERIFY_ONLY=0
if [ "${1:-}" = "--verify" ]; then
    VERIFY_ONLY=1
    rm -rf "$PROJECT_DIR/data/db" "$PROJECT_DIR/data/anchors"
    trap 'docker compose down -v' EXIT
fi

mkdir -p \
    "$PROJECT_DIR/data/anchors" \
    "$PROJECT_DIR/data/db/records" \
    "$PROJECT_DIR/data/db/control_plane" \
    "$PROJECT_DIR/data/db/core" \
    "$PROJECT_DIR/data/db/channel" \
    "$PROJECT_DIR/data/db/egress"

if [ ! -f "$PROJECT_DIR/secrets/service_keys.yaml" ]; then
    echo "Generating fresh random Ed25519 keypairs and scoped service bundles..."
    mkdir -p "$PROJECT_DIR/secrets"
    if command -v uv >/dev/null 2>&1; then
        uv run python -m scripts.gen_keys
    else
        docker build -q -t fs-servicing-backend:ci -f Dockerfile .
        docker run --rm -v "$PROJECT_DIR/secrets:/app/secrets" \
            fs-servicing-backend:ci uv run --no-sync python -m scripts.gen_keys
    fi
fi

echo "Building and starting Docker Compose stack..."
docker compose up -d --build --wait

if [ "$VERIFY_ONLY" -eq 1 ]; then
    echo "Running end-to-end verification and auditor_check inside tools container..."
    docker compose --profile tools run --rm tools \
        uv run --no-sync python -m scripts.compose_e2e_check --skip-docker-exec
    echo "Running host-side Docker network isolation checks (with positive controls)..."
    docker compose exec -T mail-hold python -c "import urllib.request; urllib.request.urlopen('http://core:8020/health', timeout=2); print('ALLOWED_OK')"
    if docker compose exec -T mail-hold python -c "import sys, urllib.request
try:
    urllib.request.urlopen('http://card-vendor:8401/health', timeout=2)
except Exception as exc:
    sys.stderr.write(f'BLOCKED:{type(exc).__name__}\n')
    sys.exit(1)
sys.exit(0)"; then
        echo "ERROR: mail-hold unexpectedly reached card-vendor!" >&2
        exit 1
    fi
else
    echo "Applying deployer-signed catalog baseline (internal specialists + card-vendor)..."
    docker compose --profile tools run --rm tools \
        uv run --no-sync python -m scripts.register_agents \
        --docker \
        --apply-baseline \
        --vendor-url "http://card-vendor:8401"
    echo ""
    echo "Springfield Savings demo stack is live:"
    echo "  Web UI & Staff Console : http://127.0.0.1:3000"
    echo "  John's Phone Simulator : http://127.0.0.1:8402"
    echo "  Auditor Check CLI      : docker compose --profile tools run --rm tools uv run --no-sync python -m scripts.auditor_check"
    echo "  Stop stack             : docker compose down -v"
fi
