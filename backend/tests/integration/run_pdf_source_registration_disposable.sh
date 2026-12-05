#!/usr/bin/env bash
# Run register_pdf_source against a throwaway PostgreSQL/PostgREST pair (tmpfs, uniquely named project).
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-pdf-source-reg-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
)
cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest
"${compose[@]}" run --no-deps --rm -e PDF_PAGE_LOCATOR_DISPOSABLE=1 tests \
  tests/integration/test_pdf_source_registration_disposable.py -q -p no:cacheprovider
