#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
project="amg-queue-redis-$$"
override="$(mktemp "${TMPDIR:-/tmp}/amg-queue-redis.XXXXXX")"
cat > "$override" <<'YAML'
services:
  celery-otel-api:
    entrypoint: [python, -m, tests.integration.queued_trace_redis_api]
YAML
dc() { docker compose --project-name "$project" --env-file /dev/null -f "$root/backend/tests/integration/compose.celery-otel.yml" -f "$override" "$@"; }
cleanup() {
    rc=$?
    if [[ $rc -ne 0 ]]; then dc logs --tail=60 celery-otel-api >&2 || true; fi
    dc down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -f "$override"
}
trap cleanup EXIT
dc up -d --wait redis-test jaeger-test
dc up -d --no-deps --wait celery-otel-api
dc run --rm -T --no-deps --entrypoint python celery-otel-tests -m tests.integration.queued_trace_redis_probe
