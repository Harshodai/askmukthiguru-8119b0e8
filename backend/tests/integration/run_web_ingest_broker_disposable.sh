#!/usr/bin/env bash
# Runs the website-ingestion integration test against a disposable compose stack (real broker),
# uniquely named per run and torn down afterwards so runs cannot share state.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
compose_project="amg-web-ingest-$(date +%s)-$$"
compose_args=(
  -p "$compose_project"
  -f "$script_dir/compose.evidence.yml"
  -f "$script_dir/compose.web-ingest-broker.yml"
)

cleanup() {
  rtk docker compose "${compose_args[@]}" down --volumes --remove-orphans
}
trap cleanup EXIT INT TERM

# The unique Compose project owns only tmpfs databases and disposable containers.
# The worker/test containers mask repository env files and use fixture-only keys.
rtk docker compose "${compose_args[@]}" up \
  --abort-on-container-exit \
  --exit-code-from web-ingest-tests \
  web-ingest-tests
