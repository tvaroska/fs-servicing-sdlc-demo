#!/usr/bin/env bash
# Start all Pass B services in the correct order with health-check waits.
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
    local max_attempts=20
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

# Clear logs from previous run
rm -f "$PROJECT_DIR/logs/app.jsonl"

# Generate fresh Ed25519 and service keys if not present
if [ ! -f "$PROJECT_DIR/secrets/service_keys.yaml" ]; then
    echo "Generating cryptographic keys in secrets/..."
    uv run python -m scripts.gen_keys
fi

echo "Starting Records Service (port 8400)..."
uv run python -m bank.records.server &
wait_for_health "http://localhost:8400/health" "Records Service"

echo "Starting Control Plane (port 8000)..."
uv run python -m bank.control_plane.server &
wait_for_health "http://localhost:8000/health" "Control Plane"

echo "Starting Core Banking Service (port 8500)..."
uv run python -m bank.core.server &
wait_for_health "http://localhost:8500/health" "Core Banking Service"

echo "Seeding baseline Dana/COO catalog approvals and registering internal specialists..."
uv run python -m scripts.register_agents --control-plane-url "http://localhost:8000" --seed-approvals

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
echo "  Records Service:           http://localhost:8400"
echo "  Control Plane:             http://localhost:8000"
echo "  Core Banking:              http://localhost:8500"
echo "  Address Change Specialist: http://localhost:8201"
echo "  Mail Hold Specialist:      http://localhost:8202"
echo "  Close Account Specialist:  http://localhost:8204"
echo "  Orchestrator:              http://localhost:8100"
echo "  Channel Service:           http://localhost:8300"
echo "  UI (Next.js BFF):          http://localhost:3000"
wait
