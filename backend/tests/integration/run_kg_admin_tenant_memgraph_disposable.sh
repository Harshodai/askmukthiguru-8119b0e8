#!/usr/bin/env bash
# OPEN-ENG-07: global-admin graph tenant behaviour against a REAL, throwaway Memgraph.
# Unique project name, tmpfs data, internal network, torn down on exit; touches no existing stack.
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-kg-admin-tenant-$$-$(date +%s)"
compose=(docker compose --env-file /dev/null --project-name "$project" -f "$script_dir/compose.evidence.yml")
cleanup() { "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait memgraph
"${compose[@]}" run --no-deps --rm -e KG_ADMIN_TENANT_DISPOSABLE=1 tests \
  tests/integration/test_kg_admin_tenant_memgraph_disposable.py -q -p no:cacheprovider
