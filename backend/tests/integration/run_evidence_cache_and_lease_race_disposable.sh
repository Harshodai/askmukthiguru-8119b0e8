#!/usr/bin/env bash
# Real Postgres + PostgREST + Redis only (no Qdrant/Memgraph): cache withdrawal in strict
# canonical-adapter mode, and claim-vs-supersede/enqueue-successor races. Unique project name,
# tmpfs data, internal network, torn down on exit; touches no existing stack or volume.
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-cache-lease-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
)
cleanup() { "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest chat-redis
"${compose[@]}" run --no-deps --rm -e EVIDENCE_REAL_STORE_DISPOSABLE=1 -e LEASE_RACE_ITERATIONS="${LEASE_RACE_ITERATIONS:-50}" tests \
  tests/integration/test_cache_withdrawal_real_stores_disposable.py \
  tests/integration/test_outbox_lease_supersede_race_disposable.py \
  -v -p no:cacheprovider -s -o faulthandler_timeout=60
