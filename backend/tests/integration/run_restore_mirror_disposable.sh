#!/usr/bin/env bash
# Run the receipt-mirror recovery drill only on tmpfs-backed disposable stores.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-restore-mirror-$$-$(date +%s)"
compose=(docker compose --env-file /dev/null --project-name "$project" -f "$script_dir/compose.evidence.yml")
cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest chat-redis
"${compose[@]}" run --no-deps --rm tests \
  tests/integration/test_restore_mirror_postgrest.py -q -p no:cacheprovider
"${compose[@]}" exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres \
  < "$script_dir/assert_restore_mirror_database.sql"
