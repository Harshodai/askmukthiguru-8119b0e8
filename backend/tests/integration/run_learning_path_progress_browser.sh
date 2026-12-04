#!/usr/bin/env bash
# Authenticated browser -> real learning-path API -> disposable Postgres journey.
#
# REAL: local Supabase Auth (GoTrue) issues the user's JWT, verified by the API
#   against its public JWKS; the production learning-path router; PostgREST;
#   PostgreSQL with the real consent and learning-progress migrations (triggers,
#   FKs, RLS); the built frontend driven by Chromium.
# FIXTURE-BACKED: the disposable Postgres (tmpfs, destroyed on exit) with a
#   minimal auth.users shell, the seeded synthetic governed evidence, and the
#   keyed /__test/* endpoints used only to create consent receipts.
# Nothing here reaches a hosted service; all ports bind to loopback.
# Requires the cached Compose images, including backend-backend:latest. The
# fixture mounts the current backend source and never rebuilds that shared tag.
set -euo pipefail
umask 077

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
integration_dir="$repo_root/backend/tests/integration"
project="amg-learning-progress-$$-$(date +%s)"
fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/amg-learning-progress.XXXXXX")"
compose=(
    docker compose --project-name "$project" --env-file /dev/null
    -f "$integration_dir/compose.learning-path.yml"
    -f "$integration_dir/compose.learning-path-browser.yml"
    -f "$integration_dir/compose.learning-path-progress-browser.yml"
)
preview_pid=""

cleanup() {
    if [[ -n "$preview_pid" ]] && kill -0 "$preview_pid" 2>/dev/null; then
        kill "$preview_pid" >/dev/null 2>&1 || true
        wait "$preview_pid" >/dev/null 2>&1 || true
    fi
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -rf -- "$fixture_dir"
}
trap cleanup EXIT INT TERM

if ! command -v supabase >/dev/null 2>&1; then
    echo "ERROR: Supabase CLI is required to discover local Auth." >&2
    exit 1
fi

supa_json="$(cd "$repo_root" && supabase status --output json 2>/dev/null || true)"
if [[ -z "$supa_json" ]]; then
    echo "ERROR: Local Supabase status returned no configuration; no stack was started." >&2
    exit 1
fi

read_supa_field() {
    python3 -c '
import json, sys
data = json.load(sys.stdin)
print(data.get(sys.argv[1], ""))
' "$1" <<< "$supa_json"
}

supa_api_url="$(read_supa_field API_URL)"
supa_anon_key="$(read_supa_field ANON_KEY)"
supa_service_key="$(read_supa_field SERVICE_ROLE_KEY)"
supa_api_url="${supa_api_url%/}"
if [[ ! "$supa_api_url" =~ ^http://(127\.0\.0\.1|localhost):(54321|55321)$ ]] \
    || [[ -z "$supa_anon_key" || -z "$supa_service_key" ]]; then
    echo "ERROR: This runner requires local loopback Supabase Auth on port 54321 or 55321." >&2
    exit 1
fi

auth_port="${supa_api_url##*:}"
auth_port="${auth_port%/}"
if ! curl --silent --show-error --fail \
    -H "apikey: $supa_anon_key" \
    "$supa_api_url/auth/v1/.well-known/jwks.json" \
    -o "$fixture_dir/public-jwks.json"; then
    echo "ERROR: Could not read the local Auth public JWKS; no hosted endpoint is permitted." >&2
    exit 1
fi
python3 - "$fixture_dir/public-jwks.json" <<'PY'
import json, pathlib, sys
data = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
keys = data.get("keys") if isinstance(data, dict) else None
private = {"d", "p", "q", "dp", "dq", "qi", "k"}
if not isinstance(keys, list) or not keys or any(
    not isinstance(key, dict) or private.intersection(key) for key in keys
):
    raise SystemExit("ERROR: Local Auth returned no public-only JWKS.")
PY

pick_free_port() {
    python3 -c '
import socket
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])
'
}

api_port="${LEARNING_PATH_PROGRESS_API_PORT:-$(pick_free_port)}"
# The shared browser fixture API only allows the 127.0.0.1:4174 CORS origin, so the
# preview must default to that port (--strictPort fails loudly if it is taken).
vite_port="${LEARNING_PATH_PROGRESS_VITE_PORT:-4174}"
for port in "$api_port" "$vite_port"; do
    if [[ ! "$port" =~ ^[0-9]+$ ]] || (( port < 1024 || port > 65535 )); then
        echo "ERROR: API and preview ports must be valid unprivileged TCP ports." >&2
        exit 1
    fi
done

cat > "$fixture_dir/learning-path-gateway.conf" <<'NGINX'
server {
    listen 8000;
    server_name _;
    location = /api/health {
        limit_except GET { deny all; }
        proxy_pass http://api:8000/api/health;
    }
    location = /__test/fixture {
        limit_except GET { deny all; }
        proxy_pass http://api:8000/__test/fixture;
        proxy_set_header X-Learning-Fixture-Key $http_x_learning_fixture_key;
    }
    location ~ ^/__test/consent/[0-9a-fA-F-]+$ {
        limit_except POST { deny all; }
        proxy_pass http://api:8000;
        proxy_set_header X-Learning-Fixture-Key $http_x_learning_fixture_key;
    }
    location ^~ /api/learning-paths {
        limit_except GET POST OPTIONS { deny all; }
        proxy_pass http://api:8000;
        proxy_set_header Host $host;
        proxy_set_header Authorization $http_authorization;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    location / { return 404; }
}
NGINX
cat > "$fixture_dir/compose-overlay.yml" <<EOF
services:
  browser-gateway:
    ports:
      - "127.0.0.1:$api_port:8000"
    volumes:
      - $fixture_dir/learning-path-gateway.conf:/etc/nginx/conf.d/default.conf:ro
EOF

compose+=( -f "$fixture_dir/compose-overlay.yml" )
export LEARNING_PATH_AUTH_PORT="$auth_port"
export LEARNING_PATH_API_PORT="$api_port"
export LEARNING_PATH_JWKS_FILE="$fixture_dir/public-jwks.json"

echo "[learning-progress] Starting an isolated disposable API/database stack on loopback port $api_port..."
if ! "${compose[@]}" up -d --wait --no-build --pull never db rest api browser-gateway; then
    "${compose[@]}" logs --no-color --tail 45 db rest api >&2 || true
    exit 1
fi
for (( attempt = 0; attempt < 45; attempt++ )); do
    if curl --silent --fail "http://127.0.0.1:$api_port/api/health" >/dev/null; then
        break
    fi
    if (( attempt == 44 )); then
        echo "ERROR: Disposable learning-path API did not become healthy." >&2
        exit 1
    fi
    sleep 1
done

pushd "$repo_root" >/dev/null
echo "[learning-progress] Building the frontend against local Auth and the disposable API..."
# Use the normal Vite build with a fixture mode to skip the production bundle
# report in the shared dist directory. Deep links need SPA fallback only.
printf 'export default {}\n' > "$fixture_dir/vite-preview.config.mjs"
VITE_BACKEND_URL="http://127.0.0.1:$api_port" \
VITE_NATIVE_BACKEND="" \
VITE_GOOGLE_CLIENT_ID="" \
VITE_ENABLE_E2E_DIAGNOSTICS="true" \
VITE_SUPABASE_URL="$supa_api_url" \
VITE_SUPABASE_PUBLISHABLE_KEY="$supa_anon_key" \
    ./node_modules/.bin/vite build --mode learning-progress-fixture --outDir "$fixture_dir/dist" >/dev/null

./node_modules/.bin/vite preview "$fixture_dir" --config "$fixture_dir/vite-preview.config.mjs" \
    --host 127.0.0.1 --port "$vite_port" --strictPort \
    >"$fixture_dir/vite.log" 2>&1 &
preview_pid=$!
for (( attempt = 0; attempt < 30; attempt++ )); do
    if curl --silent --fail "http://127.0.0.1:$vite_port/" >/dev/null; then
        break
    fi
    if (( attempt == 29 )); then
        echo "ERROR: Frontend preview did not bind to loopback." >&2
        exit 1
    fi
    sleep 1
done

echo "[learning-progress] Running the authenticated mobile browser journey..."
SUPABASE_URL="$supa_api_url" \
SUPABASE_ANON_KEY="$supa_anon_key" \
SUPABASE_SERVICE_ROLE_KEY="$supa_service_key" \
BASE_URL="http://127.0.0.1:$vite_port" \
LEARNING_PATH_BACKEND_URL="http://127.0.0.1:$api_port" \
LEARNING_PATH_AUTH_PORT="$auth_port" \
LEARNING_PATH_FIXTURE_SECRET="learning-path-browser-fixture-only" \
LEARNING_PATH_PROGRESS_DISPOSABLE_BROWSER=1 \
    ./node_modules/.bin/playwright test tests/e2e/learning-path-progress-real-backend.spec.ts \
        --project="Mobile Chrome" --workers=1 --retries=0 --reporter=list --output="$fixture_dir/results" \
        --timeout=60000 || {
    status=$?
    # Keep failures diagnosable: the stack is destroyed on exit, so dump its logs first.
    # Health probes fire every second, so filter them or they bury the real requests.
    for svc in api rest; do
        "${compose[@]}" logs --no-color "$svc" 2>&1 | grep -v '/api/health' | tail -60 >&2 || true
    done
    exit "$status"
}
popd >/dev/null
