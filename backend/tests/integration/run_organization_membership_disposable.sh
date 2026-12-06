#!/usr/bin/env bash
set -euo pipefail
# Always creates its own throwaway cluster; never accepts a connection URL.
# Why a container: the host initdb/pg_ctl path failed on macOS ("could not start
# server"), most likely because the Unix socket under the long $TMPDIR exceeds
# the 103-byte socket path limit. A no-network postgres:16-alpine container (same
# pattern as run_account_erasure_assistant_race.sh) is disposable and host-independent.
# The repo is mounted read-only so the verify script's `\ir` migration includes resolve.
fixture_dir="$(cd "$(dirname "$0")" && pwd)"
repo_root="$(cd "$fixture_dir/../../.." && pwd)"
container="amg-org-membership-$$"

cleanup() {
  docker stop "$container" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

docker run --detach --rm --name "$container" --network none --read-only \
  --memory 512m --cpus 1 \
  --tmpfs /var/lib/postgresql/data --tmpfs /var/run/postgresql \
  --tmpfs /tmp --tmpfs /dev/shm \
  -v "$repo_root:/repo:ro" \
  -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16-alpine >/dev/null

ready=0
for _ in $(seq 1 60); do
  if docker exec "$container" pg_isready -U postgres >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" != 1 ]]; then
  echo "Disposable PostgreSQL did not become ready" >&2
  exit 1
fi

docker exec "$container" psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres \
  -f /repo/backend/tests/integration/organization_membership_verify.sql
