#!/usr/bin/env bash
# Keep the migrated database and browser credentials inside this fixture.
set -euo pipefail

directory="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd -- "$directory/../../.." && pwd)"
fixture="$(mktemp -d)"
project="tenant-history-browser-$$"
secret="disposable-conversation-history-fixture-secret"
cat > "$fixture/ports.yml" <<'EOF'
services:
  editorial-integration-rest:
    environment:
      PGRST_DB_ANON_ROLE: anon
    ports:
      - "127.0.0.1::3000"
    networks:
      - default
      - browser
networks:
  browser: {}
EOF
compose=(
    docker compose --project-name "$project" --env-file /dev/null
    -f "$directory/compose.evidence.yml" -f "$fixture/ports.yml"
)
cleanup() {
    "${compose[@]}" down --volumes >/dev/null 2>&1
    rm -rf -- "$fixture"
}
trap cleanup EXIT

"${compose[@]}" up -d --wait db editorial-integration-rest
rest_origin="http://$("${compose[@]}" port editorial-integration-rest 3000)"
case "$rest_origin" in
    http://127.0.0.1:*) ;;
    *) echo "Refusing to use a non-loopback PostgREST origin." >&2; exit 1 ;;
esac

cd "$root"
unset BASE_URL
CI=1 SUPABASE_URL="$rest_origin" SUPABASE_ANON_KEY=sb_publishable_local_fixture \
    TENANT_HISTORY_REST_URL="$rest_origin" TENANT_HISTORY_FIXTURE_SECRET="$secret" \
    ./node_modules/.bin/playwright test tests/e2e/tenant-history-switch.spec.ts \
    --project=chromium --retries=0 --reporter=list --output="$fixture/results"
