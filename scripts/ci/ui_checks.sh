#!/usr/bin/env bash
set -euo pipefail

npm ci
npm run lint
npx tsc --noEmit
npm test
npm run build
