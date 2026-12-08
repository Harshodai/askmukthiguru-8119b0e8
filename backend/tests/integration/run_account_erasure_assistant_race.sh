#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/../../.." && pwd)"
container="amg-erasure-assistant-race-$$"

cleanup() {
  docker stop "$container" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

docker run --detach --rm --name "$container" --network none --read-only \
  --memory 512m --cpus 1 \
  --tmpfs /var/lib/postgresql/data --tmpfs /var/run/postgresql \
  --tmpfs /tmp --tmpfs /dev/shm \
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

docker exec -i "$container" psql -v ON_ERROR_STOP=1 -U postgres \
  < "$script_dir/account_erasure_assistant_race_bootstrap.sql"
docker exec -i "$container" psql -v ON_ERROR_STOP=1 -U postgres \
  < "$repo_root/supabase/migrations/20261205180000_account_erasure_assistant_race_guard.sql"
docker exec -i "$container" psql -v ON_ERROR_STOP=1 -U postgres \
  < "$repo_root/supabase/tests/account_erasure_assistant_race.sql"

echo "Account-erasure assistant FK race drill passed on disposable PostgreSQL."
