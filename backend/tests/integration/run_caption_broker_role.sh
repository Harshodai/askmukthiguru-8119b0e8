#!/usr/bin/env bash
# Disposable Redis/Celery caption journey with separate isolated and general workers.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
DIR="$ROOT/backend/tests/integration"
PROJECT="amg-caption-role-$$-${RANDOM}"
compose=(docker compose --env-file /dev/null -p "$PROJECT" -f "$DIR/compose.evidence.yml" -f "$DIR/compose.caption-broker.yml")
cleanup() { "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
"${compose[@]}" up -d --build --wait db editorial-integration-rest qdrant redis-test caption-broker-gateway caption-egress-gateway
"${compose[@]}" up -d caption-ingest-worker caption-general-worker caption-leaky-worker
"${compose[@]}" exec -T caption-leaky-worker python -c "import socket; socket.create_connection(('1.1.1.1', 443), timeout=3).close()"
if ! "${compose[@]}" run --rm --no-deps caption-broker-tests; then
  "${compose[@]}" logs --no-color caption-ingest-worker caption-general-worker caption-egress-gateway
  exit 1
fi
