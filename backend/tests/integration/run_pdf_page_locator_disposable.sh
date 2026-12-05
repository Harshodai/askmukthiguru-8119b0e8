#!/usr/bin/env bash
# Run canonical PDF page-locator registration and governance replay only on tmpfs-backed stores.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-pdf-page-locator-$$-$(date +%s)"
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
  tests/integration/test_pdf_page_locator_disposable.py -q -p no:cacheprovider
