#!/usr/bin/env bash
# Runs the projection-recovery phases one pytest invocation at a time on a disposable stack, so
# each phase (register, projection outage, recover/correct/withdraw) starts from a known state.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-web-projection-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
  -f "$script_dir/compose.web-ingest-broker.yml"
  -f "$script_dir/compose.web-ingest-projection.yml"
)

# REAL: broker, workers, Postgres/PostgREST, Qdrant (really stopped), Memgraph, OKF projection.
# FIXTURE: synthetic page text + constant embeddings; all state is tmpfs in a unique project.
cleanup() {
  # Workers' logs are the only evidence when a phase fails; dump before teardown destroys them.
  if [ "${failed:-0}" = 1 ]; then
    "${compose[@]}" logs --no-color --tail 80 web-ingest-worker web-ingest-projection-worker >&2 || true
  fi
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap 'failed=1' ERR
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest qdrant memgraph chat-redis redis-test web-ingest-gateway
"${compose[@]}" up -d web-ingest-worker web-ingest-projection-worker

# Why node ids: the three tests share state across phases and the Qdrant outage between them, so
# each phase must run exactly one test; running the whole file in one phase breaks the ordering.
run_phase() {
  local test_name="$1"
  "${compose[@]}" run --no-deps --rm tests \
    "tests/integration/test_web_ingest_outbox_projection_recovery.py::$test_name" -q -p no:cacheprovider
}

run_phase test_setup_normal_url_registration_and_review_without_projection
"${compose[@]}" stop qdrant
run_phase test_projection_store_outage_records_retryable_delivery
"${compose[@]}" start qdrant
run_phase test_recover_correct_and_withdraw_across_real_projection_worker
