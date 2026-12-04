#!/usr/bin/env bash
# End-to-end seeker chat browser verification against real Vite UI, real Supabase Auth,
# real FastAPI routes (zero mocked /api/* HTTP routes), real ONNX BGE-M3 embeddings,
# and disposable PostgreSQL/PostgREST/Qdrant/Redis stores.
set -euo pipefail
umask 077

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
integration_dir="$repo_root/backend/tests/integration"
project="amg-seeker-live-$$"
compose_file="$integration_dir/compose.seeker-live.yml"

if ! command -v supabase >/dev/null 2>&1; then
    echo "ERROR: The Supabase CLI is required to discover local Auth." >&2
    exit 1
fi

supa_json="$(cd "$repo_root" && supabase status --output json 2>/dev/null || true)"
if [[ -z "$supa_json" ]]; then
    echo "ERROR: Local Supabase status returned no configuration." >&2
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

if [[ ! "$supa_api_url" =~ ^http://(127\.0\.0\.1|localhost):[0-9]+$ || -z "$supa_anon_key" || -z "$supa_service_key" ]]; then
    echo "ERROR: Expected a loopback Supabase API_URL and local Auth keys." >&2
    exit 1
fi

docker_supa_url="${supa_api_url/127.0.0.1/host.docker.internal}"
docker_supa_url="${docker_supa_url/localhost/host.docker.internal}"

pick_free_port() {
    python3 -c '
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
'
}

api_port="${SEEKER_LIVE_API_PORT:-$(pick_free_port)}"
vite_port="${SEEKER_LIVE_VITE_PORT:-$(pick_free_port)}"

export SEEKER_LIVE_API_PORT="$api_port"
export SEEKER_LIVE_SUPABASE_URL="$docker_supa_url"
export SEEKER_LIVE_SUPABASE_ANON_KEY="$supa_anon_key"

compose=(
    docker compose --project-name "$project" --env-file /dev/null
    -f "$compose_file"
)

fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/amg-seeker-live.XXXXXX")"
preview_pid=""
cleanup() {
    local rc=$?
    if [[ $rc -ne 0 ]]; then
        local api_container
        api_container="$("${compose[@]}" ps -a -q seeker-api 2>/dev/null || true)"
        if [[ -n "$api_container" ]]; then
            docker inspect --format 'seeker-api state={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}' "$api_container" >&2 || true
        fi
        echo "[seeker-live] Tail of seeker-api logs on failure (rc=$rc):" >&2
        "${compose[@]}" logs --tail=80 seeker-api >&2 || true
    fi
    if [[ -n "$preview_pid" ]] && kill -0 "$preview_pid" 2>/dev/null; then
        kill "$preview_pid" >/dev/null 2>&1 || true
        wait "$preview_pid" >/dev/null 2>&1 || true
    fi
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -rf -- "$fixture_dir"
}
trap cleanup EXIT

echo "[seeker-live] Starting disposable data stores ($project)..."
"${compose[@]}" up -d --wait db editorial-integration-rest seeker-redis qdrant memgraph

echo "[seeker-live] Seeding governed passages with real ONNX BGE-M3 vectors (isolated one-shot)..."
seed_json="$("${compose[@]}" run --rm -T --no-deps --entrypoint python seeker-api /workspace/backend/tests/integration/seed_seeker_live.py seed)"
echo "[seeker-live] Seeded: $seed_json"

echo "[seeker-live] Starting seeker-api on 127.0.0.1:$api_port..."
"${compose[@]}" up -d seeker-api

echo "[seeker-live] Waiting for seeker-api /health (warming ONNX BGE-M3)..."
for (( attempt = 0; attempt < 90; attempt++ )); do
    if curl -fsS "http://127.0.0.1:$api_port/health" >/dev/null 2>&1; then
        break
    fi
    if (( attempt == 89 )); then
        echo "ERROR: seeker-api failed health check" >&2
        "${compose[@]}" logs seeker-api >&2 || true
        exit 1
    fi
    sleep 1
done

echo "[seeker-live] Building frontend bundle against http://127.0.0.1:$api_port..."
pushd "$repo_root" >/dev/null
printf 'export default {}\n' > "$fixture_dir/vite-preview.config.mjs"
VITE_BACKEND_URL="http://127.0.0.1:$api_port" \
VITE_NATIVE_BACKEND="" \
VITE_GOOGLE_CLIENT_ID="" \
VITE_ENABLE_E2E_DIAGNOSTICS="true" \
VITE_SUPABASE_URL="$supa_api_url" \
VITE_SUPABASE_PUBLISHABLE_KEY="$supa_anon_key" \
    ./node_modules/.bin/vite build --mode learning-progress-fixture --outDir "$fixture_dir/dist" >/dev/null

./node_modules/.bin/vite preview "$fixture_dir" --config "$fixture_dir/vite-preview.config.mjs" \
    --host 127.0.0.1 --port "$vite_port" --strictPort >"$fixture_dir/vite.log" 2>&1 &
preview_pid=$!
for (( attempt = 0; attempt < 30; attempt++ )); do
    if curl -fsS "http://127.0.0.1:$vite_port/" >/dev/null 2>&1; then
        break
    fi
    if (( attempt == 29 )); then
        echo "ERROR: vite preview failed to bind 127.0.0.1:$vite_port" >&2
        cat "$fixture_dir/vite.log" >&2 || true
        exit 1
    fi
    sleep 1
done

echo "[seeker-live] Running non-mocked Playwright governed chat journey on 127.0.0.1:$vite_port..."
CI=1 \
BASE_URL="http://127.0.0.1:$vite_port" \
SEEKER_LIVE_PROJECT="$project" \
SEEKER_LIVE_COMPOSE_FILE="$compose_file" \
SEEKER_LIVE_SEED_JSON="$seed_json" \
SEEKER_LIVE_BACKEND_URL="http://127.0.0.1:$api_port" \
SUPABASE_URL="$supa_api_url" \
SUPABASE_ANON_KEY="$supa_anon_key" \
SUPABASE_SERVICE_ROLE_KEY="$supa_service_key" \
    ./node_modules/.bin/playwright test tests/e2e/seeker-live-governed-chat.spec.ts \
    --project=chromium --workers=1 --retries=0 --reporter=list \
    --output="$fixture_dir/results" "$@"
popd >/dev/null
