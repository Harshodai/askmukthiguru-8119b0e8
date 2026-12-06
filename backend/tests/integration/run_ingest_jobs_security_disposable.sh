#!/usr/bin/env bash
# Runs the ingest_jobs hardening migration and its verify SQL in a throwaway Postgres container,
# then tears it down (trap) so no state survives between runs.
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/../../.." && pwd)"
compose_file="$repo_root/backend/tests/integration/compose.ingest-jobs-security.yml"
project="ingest-jobs-security-${RANDOM}-$$"
cleanup() {
  docker compose -p "$project" -f "$compose_file" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker compose -p "$project" -f "$compose_file" up -d --wait
container="$(docker compose -p "$project" -f "$compose_file" ps -q ingest-jobs-security-db)"
docker exec "$container" psql -v ON_ERROR_STOP=1 -U postgres -f /fixture/harden.sql
docker exec "$container" psql -v ON_ERROR_STOP=1 -U postgres -f /fixture/verify.sql
