#!/usr/bin/env bash
# Signed Settings -> account deletion browser journey (OPEN-ENG-12).
#
# REAL: a throwaway local Supabase stack (GoTrue Auth, PostgREST, Postgres with every
#   repo migration; unique project_id, ports 563xx, scratch copy of supabase/), the
#   production export-my-data / delete-my-account handlers under Deno, the production
#   FastAPI memory router (DELETE /api/account/purge-memory) over disposable
#   Postgres/PostgREST/Qdrant/Redis/Memgraph, and the built frontend in Chromium. The
#   journey seeds the user's data in each of those backend stores plus the JSONL compliance
#   log, then asserts each is empty and a completed erasure receipt exists afterwards.
#   Not a disposable real store: the exact-answer cache (in-memory adapter in the harness).
# FIXTURE: the Deno router + backend-down switch (settings_deletion_edge.ts), and the
#   seeker-live harness app. Nothing reaches a hosted service; all ports are loopback.
# Never runs `supabase link`, `db push` or deploy, and never touches other stacks.
set -euo pipefail
umask 077

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
integration_dir="$repo_root/backend/tests/integration"
export PATH="$HOME/.docker/bin:$PATH"
project="amg-settings-del-$$"
compose=(docker compose --project-name "$project" --env-file /dev/null -f "$integration_dir/compose.seeker-live.yml")
fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/amg-settings-del.XXXXXX")"
supa_dir="$fixture_dir/supa"
preview_pid=""; edge_pid=""; supa_started=""

pick_free_port() {
    python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'
}

cleanup() {
    local rc=$?
    if (( rc != 0 )); then
        SEEKER_LIVE_SUPABASE_ANON_KEY="${SEEKER_LIVE_SUPABASE_ANON_KEY:-cleanup-only}" \
            "${compose[@]}" logs --no-color --tail=60 seeker-api memgraph >&2 || true
        tail -40 "$fixture_dir/edge.log" >&2 2>/dev/null || true
    fi
    for pid in "$preview_pid" "$edge_pid"; do
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then kill "$pid" >/dev/null 2>&1 || true; wait "$pid" >/dev/null 2>&1 || true; fi
    done
    # Compose interpolates all services even if startup failed before Auth
    # supplied its scratch key. A placeholder permits cleanup only; no service
    # is started with it.
    SEEKER_LIVE_SUPABASE_ANON_KEY="${SEEKER_LIVE_SUPABASE_ANON_KEY:-cleanup-only}" \
        "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
    # Only the stack this script started (its own unique project_id) is stopped.
    if [[ -n "$supa_started" ]]; then supabase stop --workdir "$supa_dir" --no-backup >/dev/null 2>&1 || true; fi
    # Failure artifacts (screenshots/traces) survive only when the caller names a directory.
    if (( rc != 0 )) && [[ -n "${SETTINGS_DELETION_KEEP_RESULTS:-}" && -d "$fixture_dir/results" ]]; then
        cp -R "$fixture_dir/results" "$SETTINGS_DELETION_KEEP_RESULTS" || true
    fi
    rm -rf -- "$fixture_dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for tool in supabase deno docker; do
    command -v "$tool" >/dev/null || { echo "ERROR: $tool is required." >&2; exit 1; }
done

# --- throwaway Supabase: scratch copy of the migrations, ports shifted +2000 ---
supa_port=56321
if lsof -iTCP:"$supa_port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "ERROR: port $supa_port is already in use; refusing to share a stack." >&2; exit 1
fi
mkdir -p "$supa_dir/supabase"
cp -R "$repo_root/supabase/migrations" "$supa_dir/supabase/migrations"
# Storage and realtime stay on: older migrations insert into storage.buckets / publications.
cat > "$supa_dir/supabase/config.toml" <<TOML
project_id = "amgdeltest$$"
[api]
port = $supa_port
[db]
port = 56322
shadow_port = 56320
major_version = 17
[db.pooler]
enabled = false
[studio]
enabled = false
[inbucket]
enabled = false
[analytics]
enabled = false
[edge_runtime]
enabled = false
[auth]
enable_signup = true
[auth.email]
enable_confirmations = false
TOML
echo "[settings-del] Starting throwaway Supabase on $supa_port..."
supa_started=1
# Why retry: 56320/56322 sit inside macOS's ephemeral source-port range, so another local
# process's outbound sockets can briefly hold them ("address already in use" on bind). That
# clears in seconds; any other start failure still fails after the last attempt.
for (( attempt = 1; attempt <= 6; attempt++ )); do
    supabase start --workdir "$supa_dir" >"$fixture_dir/supa-start.log" 2>&1 && break
    supabase stop --workdir "$supa_dir" --no-backup >/dev/null 2>&1 || true
    (( attempt == 6 )) && { tail -30 "$fixture_dir/supa-start.log" >&2; exit 1; }
    echo "[settings-del] supabase start attempt $attempt failed; retrying in 20s..." >&2
    sleep 20
done
supa_json="$(supabase status --workdir "$supa_dir" --output json 2>/dev/null | python3 -c 'import sys; s=sys.stdin.read(); print(s[s.index("{"):])')"
field() { python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1],""))' "$1" <<< "$supa_json"; }
supa_api_url="$(field API_URL)"; anon="$(field ANON_KEY)"; service="$(field SERVICE_ROLE_KEY)"
[[ "$supa_api_url" == "http://127.0.0.1:$supa_port" && -n "$anon" && -n "$service" ]] || { echo "ERROR: unexpected Supabase status." >&2; exit 1; }

# --- real backend (purge route) over disposable stores ---
api_port="$(pick_free_port)"; edge_port="$(pick_free_port)"; vite_port="$(pick_free_port)"
export SEEKER_LIVE_API_PORT="$api_port"
export SEEKER_LIVE_SUPABASE_URL="http://host.docker.internal:$supa_port"
export SEEKER_LIVE_SUPABASE_ANON_KEY="$anon"
export SEEKER_LIVE_WARM_EMBEDDINGS=false   # purge never embeds; skip the ONNX warm-up
echo "[settings-del] Starting disposable backend stack ($project)..."
# Overlay: serve the harness plus the real cancel-flow router, and trust the loopback
# issuer GoTrue stamps on tokens (auth_service only hardcodes the :54321 local issuers).
cat > "$fixture_dir/overlay.yml" <<YML
services:
  seeker-api:
    environment:
      SUPABASE_JWT_ISSUER: http://127.0.0.1:$supa_port/auth/v1
    command: [tests.integration.settings_deletion_app:app, --host, 0.0.0.0, --port, "8000", --workers, "1"]
  db:
    volumes:
      - $integration_dir/settings_deletion_bootstrap.sql:/docker-entrypoint-initdb.d/06-settings-deletion.sql:ro
YML
compose+=( -f "$fixture_dir/overlay.yml" )
"${compose[@]}" up -d --wait db editorial-integration-rest seeker-redis qdrant memgraph
"${compose[@]}" up -d seeker-api
for (( i = 0; i < 90; i++ )); do
    curl -fsS "http://127.0.0.1:$api_port/api/health" >/dev/null 2>&1 && break
    (( i == 89 )) && { echo "ERROR: backend never became healthy" >&2; exit 1; }
    sleep 1
done

# --- real Edge handlers under Deno ---
EDGE_PORT="$edge_port" BACKEND_URL="http://127.0.0.1:$api_port" \
SUPABASE_URL="$supa_api_url" SUPABASE_ANON_KEY="$anon" SUPABASE_SERVICE_ROLE_KEY="$service" \
    deno run --allow-net --allow-env --allow-read "$integration_dir/settings_deletion_edge.ts" >"$fixture_dir/edge.log" 2>&1 &
edge_pid=$!
for (( i = 0; i < 60; i++ )); do
    curl -s -o /dev/null "http://127.0.0.1:$edge_port/healthz" && break
    kill -0 "$edge_pid" 2>/dev/null || { echo "ERROR: Edge runner exited" >&2; exit 1; }
    sleep 1
done

# --- frontend ---
cd "$repo_root"
printf 'export default {}\n' > "$fixture_dir/vite-preview.config.mjs"
VITE_BACKEND_URL="http://127.0.0.1:$api_port" VITE_NATIVE_BACKEND="" VITE_GOOGLE_CLIENT_ID="" \
VITE_ENABLE_E2E_DIAGNOSTICS="true" VITE_SUPABASE_URL="$supa_api_url" VITE_SUPABASE_PUBLISHABLE_KEY="$anon" \
    ./node_modules/.bin/vite build --mode learning-progress-fixture --outDir "$fixture_dir/dist" >/dev/null
./node_modules/.bin/vite preview "$fixture_dir" --config "$fixture_dir/vite-preview.config.mjs" \
    --host 127.0.0.1 --port "$vite_port" --strictPort >"$fixture_dir/vite.log" 2>&1 &
preview_pid=$!
for (( i = 0; i < 30; i++ )); do curl -fsS "http://127.0.0.1:$vite_port/" >/dev/null 2>&1 && break; sleep 1; done

echo "[settings-del] Running the signed Settings deletion journey..."
CI=1 BASE_URL="http://127.0.0.1:$vite_port" \
SETTINGS_ACCOUNT_DELETION_DISPOSABLE=1 \
SETTINGS_DELETION_BACKEND_URL="http://127.0.0.1:$api_port" \
SETTINGS_DELETION_EDGE_URL="http://127.0.0.1:$edge_port" \
SUPABASE_URL="$supa_api_url" SUPABASE_ANON_KEY="$anon" SUPABASE_SERVICE_ROLE_KEY="$service" \
    ./node_modules/.bin/playwright test tests/e2e/settings-account-deletion.spec.ts \
    --project=chromium --workers=1 --retries=0 --reporter=list --output="$fixture_dir/results" "$@"
