#!/usr/bin/env bash
set -euo pipefail
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-tu-scope-$$-$(date +%s)"
compose=(docker compose --env-file /dev/null --project-name "$project" -f "$script_dir/compose.evidence.yml")
cleanup() { "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
"${compose[@]}" up -d --wait memgraph
"${compose[@]}" run --no-deps --rm -e TU_GRAPH_DISPOSABLE=1 tests \
  tests/integration/test_tu_graph_scope_disposable.py \
  tests/integration/test_tu_builder_scope_disposable.py \
  tests/test_teaching_unit_graph_expansion.py \
  tests/test_antigravity_remediation_2026_11_24.py::TestMemgraphSyncDriverExpansion
