#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-web-projection-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
  -f "$script_dir/compose.web-ingest-broker.yml"
  -f "$script_dir/compose.web-ingest-projection.yml"
)

cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest qdrant memgraph chat-redis redis-test web-ingest-gateway
"${compose[@]}" up -d web-ingest-worker web-ingest-projection-worker

run_phase() {
  local phase="$1"
  "${compose[@]}" run --no-deps --rm -e "WEB_PROJECTION_PHASE=$phase" tests \
    tests/integration/test_web_ingest_outbox_projection_recovery.py -q -p no:cacheprovider
}

run_phase setup
"${compose[@]}" stop qdrant
run_phase outage
"${compose[@]}" start qdrant
run_phase recover-correct-withdraw
