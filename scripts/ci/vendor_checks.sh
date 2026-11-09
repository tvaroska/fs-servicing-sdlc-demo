#!/usr/bin/env bash
set -euo pipefail

npm ci
npm run typecheck
npm test
npm run build
mkdir -p /workspace/.ci-bin
cp "$(command -v node)" /workspace/.ci-bin/node
