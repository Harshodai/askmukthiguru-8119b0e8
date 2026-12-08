#!/usr/bin/env bash
# Prove canonical evidence projection resumes from Redis/Celery after a worker restart.
# All services, networks and data volumes belong to a unique disposable Compose project.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-canonical-projection-broker-$$-$(date +%s)"
compose=(
    docker compose --env-file /dev/null --project-name "$project"
    -f "$script_dir/compose.evidence.yml"
    -f "$script_dir/compose.web-ingest-broker.yml"
    -f "$script_dir/compose.web-ingest-projection.yml"
)
failed=0

cleanup() {
    local rc=$?
    if [[ $rc -ne 0 || $failed -ne 0 ]]; then
        echo "[canonical-projection-broker] Logs for $project:" >&2
        "${compose[@]}" logs --no-color --tail=100 web-ingest-projection-worker redis-test >&2 || true
    fi
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'failed=1; exit 1' ERR

run_phase() {
    local test_name="$1"
    "${compose[@]}" run --no-deps --rm \
        -e "CANONICAL_PROJECTION_BROKER_PROJECT=$project" \
        tests "tests/integration/test_canonical_projection_broker_recovery_20261205.py::$test_name" \
        -q -p no:cacheprovider
}

echo "[canonical-projection-broker] Starting isolated stores; Celery projection worker is intentionally stopped."
"${compose[@]}" up -d --wait db editorial-integration-rest qdrant memgraph chat-redis redis-test web-ingest-gateway
run_phase test_phase_one_commits_reviewed_source_with_pending_outbox
run_phase test_phase_two_queues_before_worker_restart

echo "[canonical-projection-broker] Starting a fresh Celery worker to consume the queued task."
# This worker inherits the backend service's HTTP healthcheck despite exposing
# no HTTP server. Let phase three's queued task result prove worker readiness.
"${compose[@]}" up -d web-ingest-projection-worker
run_phase test_phase_three_worker_restart_projects_and_replays_correction_withdrawal
