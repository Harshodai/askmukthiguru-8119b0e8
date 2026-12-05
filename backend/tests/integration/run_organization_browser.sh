#!/usr/bin/env bash
# Local Auth + real editorial/organization routers + disposable PostgREST/Postgres.
# Requires cached images and already-running local Supabase Auth on port 54321 or 55321.
# The tests create and delete synthetic Auth accounts in that local service.
set -euo pipefail
umask 077
repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/amg-org-browser.XXXXXX")"
project="amg-org-browser-$$-$(date +%s)"
compose=(docker compose --project-name "$project" --env-file /dev/null -f "$repo_root/backend/tests/integration/compose.organization-browser.yml")
preview_pid=""
started=0
cleanup() {
    if [[ -n "$preview_pid" ]]; then kill "$preview_pid" 2>/dev/null || true; wait "$preview_pid" 2>/dev/null || true; fi
    if [[ "$started" == 1 ]]; then "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true; fi
    rm -rf -- "$fixture_dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
status_args=(status --output json)
if [[ -n "${ORG_BROWSER_SUPABASE_WORKDIR:-}" ]]; then
    [[ -d "$ORG_BROWSER_SUPABASE_WORKDIR" ]] || { echo 'ERROR: Supabase workdir does not exist.' >&2; exit 1; }
    status_args+=(--workdir "$ORG_BROWSER_SUPABASE_WORKDIR")
fi
supa_json="$(cd "$repo_root" && supabase "${status_args[@]}" 2>/dev/null)" || { echo 'ERROR: Local Supabase status unavailable.' >&2; exit 1; }
read_field() { python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1" <<< "$supa_json"; }
supa_url="$(read_field API_URL)"
supa_url="${supa_url%/}"
supa_anon="$(read_field ANON_KEY)"
supa_service="$(read_field SERVICE_ROLE_KEY)"
unset supa_json
if [[ ! "$supa_url" =~ ^http://127\.0\.0\.1:(54321|55321)$ || -z "$supa_anon" || -z "$supa_service" ]]; then
    echo 'ERROR: Fixture requires local Auth on loopback port 54321 or 55321 and local keys.' >&2; exit 1
fi
curl --silent --show-error --fail -H "apikey: $supa_anon" "$supa_url/auth/v1/.well-known/jwks.json" -o "$fixture_dir/public-jwks.json"
python3 - "$fixture_dir/public-jwks.json" <<'PY'
import json, pathlib, sys
value = json.loads(pathlib.Path(sys.argv[1]).read_text())
keys = value.get('keys') if isinstance(value, dict) else None
private = {'d', 'p', 'q', 'dp', 'dq', 'qi', 'k'}
if not isinstance(keys, list) or not keys or any(not isinstance(k, dict) or private.intersection(k) for k in keys):
    raise SystemExit('ERROR: Auth JWKS must contain public keys only.')
PY
# Fail before starting if either required port is occupied; never attach to a shared service.
python3 - <<'PY'
import socket
for port in (4176, 55326):
    with socket.socket() as sock:
        try: sock.bind(('127.0.0.1', port))
        except OSError: raise SystemExit(f'ERROR: Required local port {port} is occupied.')
PY
export ORG_BROWSER_AUTH_PORT="${supa_url##*:}"
export ORG_BROWSER_JWKS_FILE="$fixture_dir/public-jwks.json"
export ORG_BROWSER_SUPABASE_ANON_KEY="$supa_anon"
started=1
"${compose[@]}" up -d --wait --no-build --pull never db rest api
for ((attempt=0; attempt<45; attempt++)); do
    if curl --silent --fail http://127.0.0.1:55326/api/health >/dev/null; then break; fi
    if ((attempt == 44)); then echo 'ERROR: Disposable API did not become ready.' >&2; exit 1; fi
    sleep 1
done
cd "$repo_root"
printf 'export default {}\n' > "$fixture_dir/vite-preview.config.mjs"
VITE_BACKEND_URL=http://127.0.0.1:55326 VITE_NATIVE_BACKEND='' VITE_GOOGLE_CLIENT_ID='' \
VITE_ENABLE_E2E_DIAGNOSTICS=true VITE_SUPABASE_URL="$supa_url" VITE_SUPABASE_PUBLISHABLE_KEY="$supa_anon" \
    ./node_modules/.bin/vite build --mode learning-progress-fixture --outDir "$fixture_dir/dist" >/dev/null
./node_modules/.bin/vite preview "$fixture_dir" --config "$fixture_dir/vite-preview.config.mjs" --host 127.0.0.1 --port 4176 --strictPort >"$fixture_dir/vite.log" 2>&1 &
preview_pid=$!
for ((attempt=0; attempt<30; attempt++)); do
    if ! kill -0 "$preview_pid" 2>/dev/null; then echo 'ERROR: Frontend preview failed to start.' >&2; exit 1; fi
    if curl --silent --fail http://127.0.0.1:4176/ >/dev/null; then break; fi
    if ((attempt == 29)); then echo 'ERROR: Frontend preview did not become ready.' >&2; exit 1; fi
    sleep 1
done
SUPABASE_URL="$supa_url" SUPABASE_ANON_KEY="$supa_anon" SUPABASE_SERVICE_ROLE_KEY="$supa_service" \
BASE_URL=http://127.0.0.1:4176 ORG_BROWSER_DISPOSABLE=1 \
    ./node_modules/.bin/playwright test tests/e2e/organization-workbench-real.spec.ts \
    --project=chromium --workers=1 --retries=0 --reporter=list --output="$fixture_dir/results" --timeout=60000
