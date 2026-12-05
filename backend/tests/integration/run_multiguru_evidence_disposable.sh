#!/usr/bin/env bash
# Run cross-guru fusion/isolation checks against private, temporary evidence stores.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-multiguru-evidence-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
)

cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest qdrant memgraph chat-redis
"${compose[@]}" run --no-deps --rm -e MULTIGURU_DISPOSABLE_EVIDENCE=1 tests \
  tests/integration/test_multiguru_evidence_disposable.py -q -p no:cacheprovider
