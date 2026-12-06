#!/usr/bin/env bash
# End-to-end browser-to-worker verification against real local Supabase Auth,
# real editorial HTTP routes, disposable PostgREST/PostgreSQL, Qdrant,
# Memgraph, Redis, Celery editorial worker, and FFmpeg.
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
integration_dir="$repo_root/backend/tests/integration"
project="antigravity-ed-live-$$"
compose_file="$integration_dir/compose.editorial-live.yml"

if ! command -v supabase >/dev/null 2>&1; then
    echo "ERROR: The Supabase CLI is required to discover local Auth." >&2
    exit 1
fi

# EDITORIAL_LIVE_SUPABASE_WORKDIR points at a throwaway Supabase (own project_id/ports) so the run
# never creates users in a developer's long-lived stack; default keeps the repo-root stack.
supa_workdir="${EDITORIAL_LIVE_SUPABASE_WORKDIR:-$repo_root}"
supa_json="$(cd "$repo_root" && supabase status --workdir "$supa_workdir" --output json 2>/dev/null || true)"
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

if [[ -z "$supa_api_url" || -z "$supa_anon_key" || -z "$supa_service_key" ]]; then
    echo "ERROR: Could not discover local Supabase API_URL / ANON_KEY / SERVICE_ROLE_KEY." >&2
    exit 1
fi
if [[ ! "$supa_api_url" =~ ^http://(127\.0\.0\.1|localhost):[0-9]+$ ]]; then
    echo "ERROR: This fixture requires loopback Supabase Auth." >&2
    exit 1
fi

if [[ -n "${EDITORIAL_LIVE_SUPABASE_WORKDIR:-}" ]]; then
    # Why: this harness gives the backend the ANON key (the long-lived stack has an implicit
    # authenticated SELECT on user_roles from older default privileges). A fresh stack from the
    # current Supabase CLI has no such default, so the admin-role check is denied and every admin
    # route 403s. Grant exactly that one privilege on the throwaway DB; no migration is changed.
    scratch_project_id="$(sed -n 's/^project_id *= *"\(.*\)"/\1/p' "$EDITORIAL_LIVE_SUPABASE_WORKDIR/supabase/config.toml")"
    docker exec "supabase_db_$scratch_project_id" psql -U postgres -v ON_ERROR_STOP=1 \
        -c 'GRANT SELECT ON public.user_roles TO authenticated;' >/dev/null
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

api_port="${EDITORIAL_LIVE_API_PORT:-$(pick_free_port)}"
vite_port="${EDITORIAL_LIVE_VITE_PORT:-$(pick_free_port)}"

export EDITORIAL_LIVE_API_PORT="$api_port"
export EDITORIAL_LIVE_SUPABASE_URL="$docker_supa_url"
export EDITORIAL_LIVE_SUPABASE_ANON_KEY="$supa_anon_key"
export EDITORIAL_LIVE_SUPABASE_JWT_ISSUER="${supa_api_url}/auth/v1"

compose=(
    docker compose --project-name "$project" --env-file /dev/null
    -f "$compose_file"
)

preview_pid=""
results_dir="$(mktemp -d "${TMPDIR:-/tmp}/amg-editorial-live-results.XXXXXX")"
cleanup() {
    local rc=$?
    # Failure artifacts survive only when the caller names a directory.
    if (( rc != 0 )) && [[ -n "${EDITORIAL_LIVE_KEEP_RESULTS:-}" ]]; then
        cp -R "$results_dir" "$EDITORIAL_LIVE_KEEP_RESULTS" || true
    fi
    rm -rf -- "$results_dir"
    if [[ -n "$preview_pid" ]] && kill -0 "$preview_pid" 2>/dev/null; then
        kill "$preview_pid" >/dev/null 2>&1 || true
        wait "$preview_pid" >/dev/null 2>&1 || true
    fi
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "[editorial-live] Starting disposable stack ($project) on 127.0.0.1:$api_port..."
"${compose[@]}" up -d --wait db editorial-integration-rest media-gateway media-redis qdrant memgraph
"${compose[@]}" up -d media-worker editorial-api

echo "[editorial-live] Waiting for editorial-api /health..."
for (( attempt = 0; attempt < 45; attempt++ )); do
    if curl -fsS "http://127.0.0.1:$api_port/health" >/dev/null 2>&1; then
        break
    fi
    if (( attempt == 44 )); then
        echo "ERROR: editorial-api failed health check" >&2
        "${compose[@]}" logs editorial-api >&2 || true
        exit 1
    fi
    sleep 1
done

echo "[editorial-live] Seeding synthetic clips, timed cues, and governed Qdrant projection..."
seed_json="$("${compose[@]}" exec -T editorial-api python /workspace/backend/tests/integration/seed_editorial_live.py seed)"
echo "[editorial-live] Seeded: $seed_json"

echo "[editorial-live] Building frontend bundle against http://127.0.0.1:$api_port..."
pushd "$repo_root" >/dev/null
VITE_BACKEND_URL="http://127.0.0.1:$api_port" \
VITE_NATIVE_BACKEND="" \
VITE_GOOGLE_CLIENT_ID="" \
VITE_ENABLE_E2E_DIAGNOSTICS="true" \
VITE_SUPABASE_URL="$supa_api_url" \
VITE_SUPABASE_PUBLISHABLE_KEY="$supa_anon_key" \
    npm run build

./node_modules/.bin/vite preview --host 127.0.0.1 --port "$vite_port" --strictPort >/tmp/"$project"-vite.log 2>&1 &
preview_pid=$!
for (( attempt = 0; attempt < 30; attempt++ )); do
    if curl -fsS "http://127.0.0.1:$vite_port/" >/dev/null 2>&1; then
        break
    fi
    if (( attempt == 29 )); then
        echo "ERROR: vite preview failed to bind 127.0.0.1:$vite_port" >&2
        cat /tmp/"$project"-vite.log >&2 || true
        exit 1
    fi
    sleep 1
done

echo "[editorial-live] Running Playwright live browser-to-worker journey..."
SUPABASE_URL="$supa_api_url" \
SUPABASE_ANON_KEY="$supa_anon_key" \
SUPABASE_SERVICE_ROLE_KEY="$supa_service_key" \
BASE_URL="http://127.0.0.1:$vite_port" \
E2E_BACKEND_URL="http://127.0.0.1:$api_port" \
EDITORIAL_LIVE_PROJECT="$project" \
EDITORIAL_LIVE_COMPOSE_FILE="$compose_file" \
EDITORIAL_LIVE_SEED_JSON="$seed_json" \
    ./node_modules/.bin/playwright test tests/e2e/editorial-idle-withdrawal-live.spec.ts tests/e2e/editorial-live-worker.spec.ts --project=chromium --workers=1 --retries=0 --reporter=list --output="$results_dir"
popd >/dev/null
