#!/usr/bin/env bash
set -euo pipefail

docker build -t fs-servicing-backend:ci -f Dockerfile .
docker build -t fs-servicing-vendor:ci -f vendor/card_services/Dockerfile ./vendor/card_services
docker build -t fs-servicing-model-gateway:ci -f model_gateway/Dockerfile .
docker build -t fs-servicing-ui:ci -f ui/Dockerfile ./ui

HOST_WS=$(docker inspect "$(hostname)" --format '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}' || true)
HOST_WS="${HOST_WS:-/workspace}"

run_compose() {
  docker run --rm --network=host \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "${HOST_WS}:${HOST_WS}" -w "${HOST_WS}" \
    gcr.io/cloud-builders/docker compose "$@"
}

cleanup_compose() {
  local code=$?
  if [ "$code" -ne 0 ]; then
    run_compose logs --tail=120 || true
  fi
  run_compose down -v || true
  rm -rf /workspace/secrets /workspace/data/anchors
}
trap cleanup_compose EXIT

rm -rf /workspace/secrets /workspace/data/anchors
mkdir -p /workspace/secrets /workspace/data/anchors
docker run --rm -v "${HOST_WS}/secrets:/app/secrets" \
  fs-servicing-backend:ci uv run --no-sync python -m scripts.gen_keys

run_compose up -d --wait

# Verify Docker `internal: true` network isolation across specialist & vendor zones
# Each check runs a positive control first and requires the expected BLOCKED error marker.
POS_MAIL_CORE=$(run_compose exec -T mail-hold python -c "import urllib.request; urllib.request.urlopen('http://core:8020/health', timeout=2); print('ALLOWED_OK')")
echo "$POS_MAIL_CORE" | grep -q "ALLOWED_OK"

set +e
NEG_MAIL_CP=$(run_compose exec -T mail-hold python -c "import sys, urllib.request
try:
    urllib.request.urlopen('http://control-plane:8000/health', timeout=2)
except Exception as exc:
    sys.stderr.write(f'BLOCKED:{type(exc).__name__}\n')
    sys.exit(1)
sys.exit(0)" 2>&1)
RC_MAIL_CP=$?
set -e
if [ "$RC_MAIL_CP" -eq 0 ] || ! echo "$NEG_MAIL_CP" | grep -q "BLOCKED:"; then
  echo "FAIL: mail-hold -> control-plane:8000 isolation check failed: rc=$RC_MAIL_CP out=$NEG_MAIL_CP"
  exit 1
fi

set +e
NEG_MAIL_VENDOR=$(run_compose exec -T mail-hold python -c "import sys, urllib.request
try:
    urllib.request.urlopen('http://card-vendor:8401/health', timeout=2)
except Exception as exc:
    sys.stderr.write(f'BLOCKED:{type(exc).__name__}\n')
    sys.exit(1)
sys.exit(0)" 2>&1)
RC_MAIL_VENDOR=$?
set -e
if [ "$RC_MAIL_VENDOR" -eq 0 ] || ! echo "$NEG_MAIL_VENDOR" | grep -q "BLOCKED:"; then
  echo "FAIL: mail-hold -> card-vendor:8401 isolation check failed: rc=$RC_MAIL_VENDOR out=$NEG_MAIL_VENDOR"
  exit 1
fi

POS_VENDOR_SELF=$(run_compose exec -T card-vendor node -e "fetch('http://card-vendor:8401/health',{signal:AbortSignal.timeout(2000)}).then((r)=>{if(!r.ok)process.exit(1);console.log('ALLOWED_OK');process.exit(0);}).catch(()=>process.exit(1))")
echo "$POS_VENDOR_SELF" | grep -q "ALLOWED_OK"

set +e
NEG_VENDOR_CORE=$(run_compose exec -T card-vendor node -e "fetch('http://core:8020/health',{signal:AbortSignal.timeout(2000)}).then(()=>process.exit(0)).catch((e)=>{console.error('BLOCKED:'+((e&&e.name)||'Error'));process.exit(1);})" 2>&1)
RC_VENDOR_CORE=$?
set -e
if [ "$RC_VENDOR_CORE" -eq 0 ] || ! echo "$NEG_VENDOR_CORE" | grep -q "BLOCKED:"; then
  echo "FAIL: card-vendor -> core:8020 isolation check failed: rc=$RC_VENDOR_CORE out=$NEG_VENDOR_CORE"
  exit 1
fi
echo "Docker network isolation checks (with positive controls) PASSED."

# Run host-side tools inside the in-network `tools` profile container
run_compose --profile tools run --rm tools \
  uv run --no-sync python -m scripts.register_agents \
  --docker \
  --apply-baseline \
  --vendor-url http://card-vendor:8401

run_compose exec -T anchor-writer \
  uv run --no-sync python -m scripts.anchor_writer --once

run_compose --profile tools run --rm tools \
  uv run --no-sync python -m scripts.compose_e2e_check --skip-docker-exec

run_compose exec -T anchor-writer \
  uv run --no-sync python -m scripts.anchor_writer --once

run_compose --profile tools run --rm tools \
  uv run --no-sync python -m scripts.auditor_check
