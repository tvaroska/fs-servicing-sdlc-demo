#!/usr/bin/env bash
# Start all Springfield Savings services locally with health-check waits.
# Usage: bash scripts/run_all.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

cleanup() {
    echo "Shutting down all services..."
    kill $(jobs -p) 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup EXIT

wait_for_health() {
    local url="$1"
    local name="$2"
    local max_attempts=30
    local attempt=0
    while [ $attempt -lt $max_attempts ]; do
        if curl -sf "$url" > /dev/null 2>&1; then
            echo "  $name is healthy."
            return 0
        fi
        attempt=$((attempt + 1))
        sleep 0.5
    done
    echo "  WARNING: $name did not become healthy after ${max_attempts} attempts."
    return 1
}

rm -f "$PROJECT_DIR/logs/app.jsonl"
mkdir -p "$PROJECT_DIR/data/anchors" "$PROJECT_DIR/data/db"

if [ ! -f "$PROJECT_DIR/secrets/service_keys.yaml" ]; then
    echo "Generating cryptographic keys in secrets/..."
    uv run python -m scripts.gen_keys
fi

export FS_MODEL="${FS_MODEL:-fs-default}"
export FS_MODEL_UPSTREAM="${FS_MODEL_UPSTREAM:-scripted/fs-default}"
export FS_MODEL_LOCATION="${FS_MODEL_LOCATION:-us-central1}"
export LITELLM_LOCAL_MODEL_COST_MAP="${LITELLM_LOCAL_MODEL_COST_MAP:-True}"
export NO_DOCS="${NO_DOCS:-True}"
export NO_OPENAPI="${NO_OPENAPI:-True}"
export LITELLM_MASTER_KEY="${LITELLM_MASTER_KEY:-sk-$(uv run --no-sync python -c 'import secrets; print(secrets.token_hex(32))')}"
export FS_MODEL_GATEWAY_URL="${FS_MODEL_GATEWAY_URL:-http://localhost:4000/v1}"
export FS_RECORDS_URL="${FS_RECORDS_URL:-http://localhost:8010}"
export FS_CONTROL_PLANE_URL="${FS_CONTROL_PLANE_URL:-http://localhost:8000}"
export FS_CORE_URL="${FS_CORE_URL:-http://localhost:8020}"
export FS_EGRESS_URL="${FS_EGRESS_URL:-http://localhost:8030}"
export FS_ORCHESTRATOR_URL="${FS_ORCHESTRATOR_URL:-http://localhost:8100}"
export FS_CHANNEL_URL="${FS_CHANNEL_URL:-http://localhost:8300}"
export FS_CARD_VENDOR_URL="${FS_CARD_VENDOR_URL:-http://localhost:8401}"
export FS_PHONE_SIMULATOR_URL="${FS_PHONE_SIMULATOR_URL:-http://localhost:8402}"
export FS_RECORDS_DB_URL="${FS_RECORDS_DB_URL:-sqlite+aiosqlite:///$PROJECT_DIR/data/db/records.db}"
export FS_CONTROL_PLANE_DB_URL="${FS_CONTROL_PLANE_DB_URL:-sqlite+aiosqlite:///$PROJECT_DIR/data/db/control_plane.db}"
export FS_CORE_DB_URL="${FS_CORE_DB_URL:-sqlite+aiosqlite:///$PROJECT_DIR/data/db/core.db}"
export FS_CHANNEL_DB_URL="${FS_CHANNEL_DB_URL:-sqlite+aiosqlite:///$PROJECT_DIR/data/db/channel.db}"
export FS_EGRESS_DB_URL="${FS_EGRESS_DB_URL:-sqlite+aiosqlite:///$PROJECT_DIR/data/db/egress.db}"

echo "Starting Records Service (port 8010)..."
uv run python -m bank.records.server &
wait_for_health "http://localhost:8010/health" "Records Service"

echo "Starting Control Plane (port 8000)..."
uv run python -m bank.control_plane.server &
wait_for_health "http://localhost:8000/health" "Control Plane"

echo "Starting Daily Anchor Writer..."
uv run python -m scripts.anchor_writer &

echo "Starting Core Banking Service (port 8020)..."
uv run python -m bank.core.server &
wait_for_health "http://localhost:8020/health" "Core Banking Service"

echo "Starting Model Gateway (port 4000)..."
uv run litellm --config model_gateway/config.yaml --port 4000 &
wait_for_health "http://localhost:4000/health/liveliness" "Model Gateway"

VENDOR_FLAG=""
if command -v node > /dev/null 2>&1 && [ -f "$PROJECT_DIR/vendor/card_services/node_modules/tsx/dist/cli.mjs" ]; then
    echo "Starting Card Services Vendor (TypeScript, port 8401)..."
    (cd "$PROJECT_DIR/vendor/card_services" && PORT=8401 FS_SECRETS_DIR="$PROJECT_DIR/secrets" node ./node_modules/tsx/dist/cli.mjs src/server.ts) &
    wait_for_health "http://localhost:8401/health" "Card Services Vendor"
    VENDOR_FLAG="--vendor-url http://localhost:8401"
fi

echo "Starting Phone Simulator (port 8402)..."
PORT=8402 uv run python -m vendor.phone_simulator.server &
wait_for_health "http://localhost:8402/health" "Phone Simulator"

echo "Applying deployer-signed catalog baseline and registering specialists..."
uv run python -m scripts.register_agents --control-plane-url "http://localhost:8000" --apply-baseline $VENDOR_FLAG

echo "Starting Address Change Specialist (port 8201)..."
uv run python -m specialists.address_change.server &

echo "Starting Mail Hold Specialist (port 8202)..."
uv run python -m specialists.mail_hold.server &

echo "Starting Open Account Specialist (port 8203)..."
uv run python -m specialists.open_account.server &

echo "Starting Close Account Specialist (port 8204)..."
uv run python -m specialists.close_account.server &

echo "Starting Egress Guard (port 8030)..."
uv run python -m bank.egress.server &

wait_for_health "http://localhost:8201/health" "Address Change Specialist"
wait_for_health "http://localhost:8202/health" "Mail Hold Specialist"
wait_for_health "http://localhost:8203/health" "Open Account Specialist"
wait_for_health "http://localhost:8204/health" "Close Account Specialist"
wait_for_health "http://localhost:8030/health" "Egress Guard"

echo "Starting Orchestrator (port 8100)..."
uv run python -m bank.orchestrator.server &
wait_for_health "http://localhost:8100/health" "Orchestrator"

echo "Starting Channel Service (port 8300)..."
uv run python -m bank.channel.server &
wait_for_health "http://localhost:8300/health" "Channel Service"

echo "Starting UI (port 3000)..."
(cd "$PROJECT_DIR/ui" && npm run dev -- --port 3000) &
wait_for_health "http://localhost:3000" "UI"

echo ""
echo "All services started. Press Ctrl+C to stop."
echo ""
echo "Services:"
echo "  Records Service:           http://localhost:8010"
echo "  Control Plane:             http://localhost:8000"
echo "  Core Banking:              http://localhost:8020"
echo "  Model Gateway:             http://localhost:4000"
echo "  Egress Guard:              http://localhost:8030"
echo "  Card Services Vendor:      http://localhost:8401"
echo "  Address Change Specialist: http://localhost:8201"
echo "  Mail Hold Specialist:      http://localhost:8202"
echo "  Open Account Specialist:   http://localhost:8203"
echo "  Close Account Specialist:  http://localhost:8204"
echo "  Orchestrator:              http://localhost:8100"
echo "  Channel Service:           http://localhost:8300"
echo "  UI (Next.js BFF):          http://localhost:3000"
wait
