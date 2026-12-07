#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
project="amg-queue-celery-$$"
override="$(mktemp "${TMPDIR:-/tmp}/amg-celery-trace.XXXXXX")"
cat > "$override" <<'YAML'
services:
  celery-otel-worker:
    entrypoint: [python, -m, tests.integration.queued_trace_celery_worker]
    healthcheck:
      disable: true
  celery-otel-api:
    entrypoint: [python, -m, tests.integration.queued_trace_celery_api]
YAML
dc() { docker compose --project-name "$project" --env-file /dev/null -f "$root/backend/tests/integration/compose.celery-otel.yml" -f "$override" "$@"; }
cleanup() {
    rc=$?
    if [[ $rc -ne 0 ]]; then dc logs --tail=60 celery-otel-api celery-otel-worker >&2 || true; fi
    dc down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -f "$override"
}
trap cleanup EXIT
dc up -d --wait celery-otel-api
dc run --rm -T --no-deps --entrypoint python celery-otel-tests -m tests.integration.queued_trace_celery_probe
