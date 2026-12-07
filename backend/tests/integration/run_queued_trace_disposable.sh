#!/usr/bin/env bash
# Real chat queue and collector on an internal-only disposable stack.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
project="amg-queue-trace-$$"
override="$(mktemp "${TMPDIR:-/tmp}/amg-queue-trace.XXXXXX.yml")"
cat > "$override" <<'YAML'
services:
  seeker-api:
    environment:
      QUEUE_ENABLED: "true"
    command: ["tests.integration.queued_trace_app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
YAML
dc() { docker compose --project-name "$project" --env-file /dev/null -f "$root/backend/tests/integration/compose.observability-load.yml" -f "$override" "$@"; }
cleanup() {
    rc=$?
    if [[ $rc -ne 0 ]]; then dc logs --tail=80 seeker-api >&2 || true; fi
    dc down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -f "$override"
}
trap cleanup EXIT
dc up -d --wait db editorial-integration-rest seeker-redis qdrant memgraph jaeger
dc run --rm -T --no-deps --entrypoint python seeker-api /workspace/backend/tests/integration/seed_seeker_live.py seed >/dev/null
dc up -d --wait seeker-api
dc run --rm -T --no-deps client /workspace/backend/tests/integration/queued_trace_probe.py
