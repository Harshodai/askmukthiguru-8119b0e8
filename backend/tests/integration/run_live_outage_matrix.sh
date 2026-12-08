#!/usr/bin/env bash
# REAL vs FIXTURE: runs the REAL /api/chat route (real FastAPI app wiring from seeker_live_app.py,
# real ONNX BGE-M3, real governed Qdrant/PostgREST/Redis/Memgraph containers) while stopping real
# containers one at a time. Only the DATA is synthetic (seed_seeker_live.py passages). Nothing
# here is mocked, and it never touches a non-disposable store: every service lives in a
# throwaway compose project that is torn down with its volumes on exit.
#
# Usage: backend/tests/integration/run_live_outage_matrix.sh [pytest args]
# Needs: docker, the backend image (SEEKER_LIVE_BACKEND_IMAGE, default backend-backend:latest).
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
integration_dir="$repo_root/backend/tests/integration"
project="amg-outage-matrix-$$"
base_compose="$integration_dir/compose.seeker-live.yml"
overlay_compose="$integration_dir/compose.live-outage-matrix.yml"

pick_free_port() {
    python3 -c '
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
'
}

api_port="${OUTAGE_MATRIX_API_PORT:-$(pick_free_port)}"

# Why placeholders: compose.seeker-live.yml requires these variables, but anonymous chat never
# calls Supabase Auth. The unroutable URL guarantees nothing real can be reached by mistake.
export SEEKER_LIVE_API_PORT="$api_port"
export SEEKER_LIVE_SUPABASE_URL="http://127.0.0.1:1"
export SEEKER_LIVE_SUPABASE_ANON_KEY="disposable-outage-matrix-key"

compose=(
    docker compose --project-name "$project" --env-file /dev/null
    -f "$base_compose" -f "$overlay_compose"
)

cleanup() {
    local rc=$?
    if [[ $rc -ne 0 ]]; then
        echo "[outage-matrix] Tail of seeker-api logs on failure (rc=$rc):" >&2
        "${compose[@]}" logs --tail=80 seeker-api >&2 || true
    fi
    # Why always down --volumes: a stopped service left behind would poison the next run.
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "[outage-matrix] Starting disposable stores ($project)..."
"${compose[@]}" up -d --wait db editorial-integration-rest seeker-redis qdrant memgraph

echo "[outage-matrix] Seeding synthetic governed passages (isolated one-shot)..."
"${compose[@]}" run --rm -T --no-deps --entrypoint python seeker-api \
    /workspace/backend/tests/integration/seed_seeker_live.py seed >/dev/null

echo "[outage-matrix] Starting seeker-api on 127.0.0.1:$api_port..."
"${compose[@]}" up -d seeker-api
for (( attempt = 0; attempt < 90; attempt++ )); do
    if curl -fsS "http://127.0.0.1:$api_port/health" >/dev/null 2>&1; then
        break
    fi
    if (( attempt == 89 )); then
        echo "ERROR: seeker-api failed health check" >&2
        exit 1
    fi
    sleep 1
done

echo "[outage-matrix] Running outage matrix (Redis, Qdrant, PostgREST one at a time)..."
cd "$repo_root/backend"
OUTAGE_MATRIX_PROJECT="$project" \
OUTAGE_MATRIX_BACKEND_URL="http://127.0.0.1:$api_port" \
OUTAGE_MATRIX_COMPOSE_FILES="$base_compose:$overlay_compose" \
SEEKER_LIVE_SUPABASE_URL="$SEEKER_LIVE_SUPABASE_URL" \
SEEKER_LIVE_SUPABASE_ANON_KEY="$SEEKER_LIVE_SUPABASE_ANON_KEY" \
SEEKER_LIVE_API_PORT="$api_port" \
    .venv/bin/pytest -q -p no:cacheprovider tests/integration/test_live_outage_matrix.py "$@"
