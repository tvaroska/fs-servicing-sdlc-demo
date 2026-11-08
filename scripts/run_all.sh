#!/usr/bin/env bash
# Start all services in the correct order with health-check waits.
# Usage: bash scripts/run_all.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

cleanup() {
    echo "Shutting down all services..."
    kill $(jobs -p) 2>/dev/null
    wait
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

echo "Starting Agent Registry (port 8000)..."
uv run python -m agents.registry.server &
wait_for_health "http://localhost:8000/health" "Agent Registry"

echo "Starting Address Change Agent (port 8201)..."
uv run python -m agents.address_change.server &

echo "Starting Mail Hold Agent (port 8202)..."
uv run python -m agents.mail_hold.server &

echo "Starting New Account Agent (port 8203)..."
uv run python -m agents.new_account.server &

echo "Starting Close Account Agent (port 8204)..."
uv run python -m agents.close_account.server &

# Wait for all execution agents to be healthy
wait_for_health "http://localhost:8201/health" "Address Change Agent"
wait_for_health "http://localhost:8202/health" "Mail Hold Agent"
wait_for_health "http://localhost:8203/health" "New Account Agent"
wait_for_health "http://localhost:8204/health" "Close Account Agent"

echo "Starting Command Agent (port 8100)..."
uv run python -m agents.command.server &
wait_for_health "http://localhost:8100/health" "Command Agent"

echo "Starting Channel Gateway (port 8300)..."
uv run python -m agents.gateway.server &
wait_for_health "http://localhost:8300/health" "Channel Gateway"

echo "Starting UI (port 3000)..."
(cd "$PROJECT_DIR/ui" && npm run dev -- --port 3000) &
wait_for_health "http://localhost:3000" "UI"

echo ""
echo "All services started. Press Ctrl+C to stop."
echo ""
echo "Services:"
echo "  Agent Registry:       http://localhost:8000"
echo "  Channel Gateway:      http://localhost:8300"
echo "  Command Agent:        http://localhost:8100"
echo "  Address Change Agent: http://localhost:8201"
echo "  Mail Hold Agent:      http://localhost:8202"
echo "  New Account Agent:    http://localhost:8203"
echo "  Close Account Agent:  http://localhost:8204"
echo "  UI:                   http://localhost:3000"
wait
