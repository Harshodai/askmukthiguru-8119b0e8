#!/usr/bin/env bash
# Governed weekly-playlist journey: scheduler -> real Redis/Celery chord ->
# real timed-caption intake -> PostgreSQL/PostgREST registry -> outbox -> Qdrant.
# REAL: broker, Celery, task bodies, PG/PostgREST (migrations), registry/outbox, Qdrant.
# FIXTURE-BACKED: playlist scrape, YouTube caption transport, embedding vectors.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
DIR="$ROOT/backend/tests/integration"
PROJECT="amg-scheduled-playlist-${USER:-local}-$$-${RANDOM}"
# compose.evidence.yml provides the disposable db/PostgREST/Qdrant (internal network).
compose=(docker compose --env-file /dev/null -p "$PROJECT" -f "$DIR/compose.evidence.yml" -f "$DIR/compose.scheduled-playlist.yml")

cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

# Only the services this journey needs; Memgraph/chat-redis stay down to save memory.
"${compose[@]}" up -d --wait db editorial-integration-rest qdrant scheduled-playlist-redis scheduled-playlist-gateway
"${compose[@]}" up -d scheduled-playlist-worker
if ! "${compose[@]}" run --no-deps --rm scheduled-playlist-tests; then
  "${compose[@]}" logs --no-color scheduled-playlist-worker
  exit 1
fi
