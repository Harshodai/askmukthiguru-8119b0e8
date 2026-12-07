#!/usr/bin/env bash
# Run disposable multi-store CorpusTakedownEngine integration tests (Qdrant + Redis + Postgres).
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-corpus-takedown-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
)

cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest qdrant chat-redis

"${compose[@]}" run --no-deps --rm -e CORPUS_TAKEDOWN_DISPOSABLE=1 tests \
  tests/integration/test_corpus_takedown_disposable.py \
  -q -p no:cacheprovider
