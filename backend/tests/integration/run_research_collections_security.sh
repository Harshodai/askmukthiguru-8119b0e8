#!/usr/bin/env bash
# Real: Postgres 16 + the production migration 20261204090000 (RLS, grants, CHECKs, composite FK).
# Fixture: roles/parent tables from research_collections_security_bootstrap.sql.
# Not proven here: PostgREST/Supabase JWT behaviour and the backend's use of these tables.
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/../../.." && pwd)"
compose_file="$repo_root/backend/tests/integration/compose.research-collections-security.yml"
project="amg-research-security-${RANDOM}-$$"
cleanup() {
  docker compose -p "$project" -f "$compose_file" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker compose -p "$project" -f "$compose_file" up -d --wait
container="$(docker compose -p "$project" -f "$compose_file" ps -q research-collections-security-db)"
docker exec "$container" psql -v ON_ERROR_STOP=1 -U postgres -f /fixture/migration.sql
docker exec "$container" psql -v ON_ERROR_STOP=1 -U postgres -f /fixture/verify.sql
echo "research_collections security check: PASS"
