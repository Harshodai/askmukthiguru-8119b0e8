#!/usr/bin/env bash
# Real: Postgres 16 + production migrations (learning path progress, facilitator follow-ups, org cascade).
# Fixture: auth.users stand-in/roles (evidence_fixture_bootstrap.sql); all rows synthetic.
# Not proven: PostgREST/GoTrue behaviour, the edge function's HTTP path (covered by deno handler tests).
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"
repo_root="$(cd "$(dirname "$0")/../../.." && pwd)"
compose_file="$repo_root/backend/tests/integration/compose.followups-learning-erasure.yml"
project="amg-fu-erasure-${RANDOM}-$$"
cleanup() { docker compose -p "$project" -f "$compose_file" down --volumes --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker compose -p "$project" -f "$compose_file" up -d --wait
container="$(docker compose -p "$project" -f "$compose_file" ps -q db)"
docker exec "$container" psql -v ON_ERROR_STOP=1 -U postgres -f /fixture/verify.sql
echo "followups/learning-path erasure drill: PASS"
