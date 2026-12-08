#!/usr/bin/env bash
# 26.3.9 / 26.9.3 collector receipt + 26.9.4 / 26.9.5 bounded ramp and soak, on a disposable
# stack (real API + Postgres/PostgREST + Qdrant + Memgraph + Redis + Jaeger) whose only
# network is internal: no provider, Supabase, Railway or other egress is possible.
# LOCAL-DISPOSABLE, not production. Env: OBS_LOAD_RAMP_S (300), OBS_LOAD_SOAK_S (1800),
# OBS_LOAD_OUT (evals/results/load_2026-12-06).
set -euo pipefail
umask 077
export PATH="$HOME/.docker/bin:$PATH"

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
compose_file="$repo_root/backend/tests/integration/compose.observability-load.yml"
project="amg-obsload-$$"
out="${OBS_LOAD_OUT:-$repo_root/evals/results/load_2026-12-06}"
ramp_s="${OBS_LOAD_RAMP_S:-300}"
soak_s="${OBS_LOAD_SOAK_S:-1800}"
# OBS_LOAD_HONOR_RETRY=1 makes the ramp back off on 429/503 like the frontend; OBS_LOAD_SOAK_S=0 skips the soak.
retry_flag=""; [[ "${OBS_LOAD_HONOR_RETRY:-0}" == "1" ]] && retry_flag="--honor-retry-after"
mkdir -p "$out"

dc() { docker compose --project-name "$project" --env-file /dev/null -f "$compose_file" "$@"; }
client() { dc run --rm -T --no-deps -v "$out:/out" client "$@"; }

sampler_pid=""
cleanup() {
    local rc=$?
    if [[ -n "$sampler_pid" ]]; then kill "$sampler_pid" >/dev/null 2>&1 || true; fi
    if [[ $rc -ne 0 ]]; then dc logs --tail=60 seeker-api >&2 || true; fi
    dc down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "[obs-load] stores ($project)"
dc up -d --wait db editorial-integration-rest seeker-redis qdrant memgraph jaeger
dc run --rm -T --no-deps --entrypoint python seeker-api \
    /workspace/backend/tests/integration/seed_seeker_live.py seed >"$out/seed.raw.json"
# L-PUBLIC-REPO-1: results are committed; keep only a hash and length of the (synthetic)
# seeded clip text, never the text itself.
python3 - "$out/seed.raw.json" "$out/seed.json" <<'PY'
import hashlib, json, sys
d = json.load(open(sys.argv[1]))
for c in d.get("clips", []):
    t = c.pop("verbatim_text", None)
    if t is not None:
        c["text_sha256"] = hashlib.sha256(t.encode()).hexdigest()
        c["text_chars"] = len(t)
json.dump(d, open(sys.argv[2], "w"), indent=2)
PY
rm -f "$out/seed.raw.json"
dc up -d --wait seeker-api

{
    echo "api_image_id=$(docker inspect --format '{{.Image}}' "$(dc ps -q seeker-api)")"
    docker info --format 'docker={{.ServerVersion}} cpus={{.NCPU}} mem_bytes={{.MemTotal}}'
    dc config --images
} >"$out/stack.txt" 2>&1 || true

echo "[obs-load] 26.9.3 collector receipt"
client /workspace/backend/tests/integration/observability_trace_probe.py >"$out/trace_receipt.json"
cat "$out/trace_receipt.json"

# docker stats sampling (every 10 s) for the whole project, load phases only.
: >"$out/docker_stats.csv"
(
    while true; do
        ts="$(date +%s)"
        # shellcheck disable=SC2046
        docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.MemPerc}}' \
            $(dc ps -q) 2>/dev/null | sed "s/^/$ts,/" >>"$out/docker_stats.csv" || true
        sleep 10
    done
) &
sampler_pid=$!

echo "[obs-load] ramp: 20 workers started evenly over 120 s, held to ${ramp_s}s, think 0"
client /workspace/evals/load/chat_load.py --api-url http://seeker-api:8000 \
    --workers 20 --ramp-s 120 --think-s 0 --duration "$ramp_s" $retry_flag --out /out/ramp.json >"$out/ramp.log"
if [[ "$soak_s" != "0" ]]; then
echo "[obs-load] soak: 5 workers, think ~1 s, ${soak_s}s"
client /workspace/evals/load/chat_load.py --api-url http://seeker-api:8000 \
    --workers 5 --ramp-s 0 --think-s 1 --duration "$soak_s" --out /out/soak.json >"$out/soak.log"
fi
echo "[obs-load] done: $out"
