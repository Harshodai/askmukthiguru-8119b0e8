#!/usr/bin/env bash
# Run against a standalone, internal-only Docker network and synthetic assets.
set -euo pipefail

directory="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="editorial-media-$$"
compose=(
    docker compose --project-name "$project"
    -f "$directory/compose.evidence.yml"
    -f "$directory/compose.editorial-media.yml"
)
cleanup() {
    "${compose[@]}" down --volumes >/dev/null
}
trap cleanup EXIT

"${compose[@]}" up -d --wait media-redis media-gateway
"${compose[@]}" up -d media-worker
"${compose[@]}" stop media-worker
"${compose[@]}" run --rm --no-deps media-tests &
test_pid=$!
for (( attempt = 0; attempt < 30; attempt++ )); do
    if [[ "$("${compose[@]}" exec -T media-redis redis-cli -n 5 LLEN editorial)" -gt 0 ]]; then
        break
    fi
    if ! kill -0 "$test_pid" 2>/dev/null; then
        break
    fi
    sleep 1
done
"${compose[@]}" start media-worker
wait "$test_pid"
