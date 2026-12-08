#!/usr/bin/env bash
# Real release + rollback drill (26.1.10): approved-corpus points copied from the LOCAL Qdrant
# (read-only) into a uniquely named throwaway Qdrant container that is removed on exit.
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
name="amg-release-drill-$$-$(date +%s)"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
# why: random host port bound to loopback only; never 6333, so the drill cannot touch live data.
docker run -d --name "$name" -p 127.0.0.1::6333 qdrant/qdrant:v1.20.0 >/dev/null
port="$(docker port "$name" 6333/tcp | head -1 | sed 's/.*://')"
for _ in $(seq 1 60); do curl -sf "http://127.0.0.1:$port/readyz" >/dev/null && break; sleep 1; done
curl -sf "http://127.0.0.1:$port/readyz" >/dev/null
py="${DRILL_PYTHON:-$root/backend/.venv/bin/python3}"
cd "$root/backend" && "$py" scripts/ops/release_corpus_drill.py --disposable "http://127.0.0.1:$port"
