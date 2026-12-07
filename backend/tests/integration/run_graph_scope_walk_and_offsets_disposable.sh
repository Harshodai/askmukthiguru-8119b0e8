#!/usr/bin/env bash
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-gsw-$$-$(date +%s)"
compose=(docker compose --env-file /dev/null --project-name "$project" -f "$script_dir/compose.evidence.yml")
cleanup() { "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
"${compose[@]}" up -d --wait memgraph
"${compose[@]}" run --no-deps --rm -e TU_GRAPH_DISPOSABLE=1 tests \
  tests/integration/test_graph_scope_walk_and_offsets_disposable.py \
  tests/test_graph_scope_all_paths.py \
  tests/test_teaching_unit_graph_builder.py
