#!/usr/bin/env bash
set -euo pipefail
# Always creates its own throwaway cluster; never accepts a connection URL.
fixture_dir="$(cd "$(dirname "$0")" && pwd)"
tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/amg-org-test.XXXXXX")"
started=0
cleanup() {
  if [[ "$started" == 1 ]]; then pg_ctl -D "$tmp_dir/data" -m immediate -w stop >/dev/null; fi
  rm -rf "$tmp_dir"
}
trap cleanup EXIT
initdb -D "$tmp_dir/data" --auth=trust --no-locale >/dev/null
pg_ctl -D "$tmp_dir/data" -l "$tmp_dir/postgres.log" -o "-k $tmp_dir -h ''" -w start >/dev/null
started=1
psql -X -h "$tmp_dir" -d postgres -v ON_ERROR_STOP=1 -f "$fixture_dir/organization_membership_verify.sql"
