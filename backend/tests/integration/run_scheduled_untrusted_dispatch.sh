#!/usr/bin/env bash
# Disposable APScheduler -> isolated Celery queue test; synthetic sources only.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
DIR="$ROOT/backend/tests/integration"
PROJECT="amg-scheduled-role-$$-${RANDOM}"
compose=(docker compose --env-file /dev/null -p "$PROJECT" -f "$DIR/compose.evidence.yml" -f "$DIR/compose.caption-broker.yml")
cleanup() { "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
"${compose[@]}" up -d --build --wait db editorial-integration-rest qdrant redis-test caption-broker-gateway caption-egress-gateway
"${compose[@]}" up -d caption-ingest-worker caption-general-worker
if ! "${compose[@]}" run --rm --no-deps caption-broker-tests tests/integration/test_scheduled_untrusted_dispatch.py; then
  "${compose[@]}" logs --no-color caption-ingest-worker caption-general-worker
  exit 1
fi
