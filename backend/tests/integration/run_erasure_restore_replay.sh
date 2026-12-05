#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
compose_file="$repo_root/backend/tests/integration/compose.erasure-restore-replay.yml"
project="amg-erasure-restore-$RANDOM-$$"
compose=(docker compose --project-name "$project" --env-file /dev/null -f "$compose_file")

cleanup() {
    local rc=$?
    if (( rc != 0 )); then
        "${compose[@]}" logs --no-color controller tests >&2 || true
    fi
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

"${compose[@]}" up -d --wait db restore-db source-rest restore-rest qdrant restore-qdrant chat-redis restore-redis memgraph restore-memgraph controller
"${compose[@]}" run --rm --no-deps tests
"${compose[@]}" wait controller >/dev/null
