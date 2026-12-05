#!/usr/bin/env bash
# REAL vs FIXTURE: real /api/chat, Postgres/PostgREST, Qdrant, Redis and Memgraph in a throwaway
# Compose project. Deterministic synthetic embeddings and a local OpenAI-compatible provider
# fixture keep this outage drill bounded and free of hosted services or credentials. The
# disposable overlay disables the separate on-device intent model to avoid unrelated HF fetches.
# Usage: bash backend/tests/integration/run_served_chat_memgraph_provider_outages.sh [pytest args]
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
integration_dir="$repo_root/backend/tests/integration"
project="amg-outage-provider-$$"
base_compose="$integration_dir/compose.seeker-live.yml"
outage_compose="$integration_dir/compose.live-outage-matrix.yml"
temp_dir="$(mktemp -d "${TMPDIR:-/tmp}/amg-outage-provider.XXXXXX")"
overlay_compose="$temp_dir/compose.local-provider.yml"

pick_free_port() {
    python3 -c '
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
'
}

api_port="${OUTAGE_PROVIDER_API_PORT:-$(pick_free_port)}"
export OUTAGE_PROVIDER_FIXTURE_SCRIPT="$temp_dir/provider_fixture.py"
export OUTAGE_PROVIDER_SITE_CUSTOMIZE="$temp_dir/sitecustomize.py"
export SEEKER_LIVE_API_PORT="$api_port"
# Deliberately unroutable: anonymous local chat does not call Supabase Auth.
export SEEKER_LIVE_SUPABASE_URL="http://127.0.0.1:1"
export SEEKER_LIVE_SUPABASE_ANON_KEY="disposable-outage-provider-key"

cat >"$overlay_compose" <<EOF
services:
  seeker-api:
    environment:
      FIRST_PERSON_LLM_PROVIDER: vllm
      VLLM_BASE_URL: http://provider-fixture:8765
      # Allow the first local connection and normal scoring call to complete. The fixture's
      # timeout case sleeps longer than this bounded request deadline.
      VLLM_TIMEOUT_S: "3"
      VLLM_FIXED_COST_PER_CALL_USD: "0"
      FIRST_PERSON_RELEVANCE_GATE_ENABLED: "true"
      FIRST_PERSON_RELEVANCE_MAX_ATTEMPTS: "1"
      FIRST_PERSON_RELEVANCE_TIMEOUT_S: "4"
      # Non-schema model selects the scorer's strict comma-separated score contract.
      FIRST_PERSON_RELEVANCE_MODEL: outage-fixture-score
      FIRST_PERSON_ANSWERABILITY_CHECK_ENABLED: "false"
      # FullJitterBackoff treats this as total attempts and rejects values below one.
      LLM_MAX_RETRIES: "1"
      # The keyword intent path remains active; skip its separate MiniLM/Hugging Face load.
      ON_DEVICE_INTENT_ENCODER_ENABLED: "false"
      # Prevent any non-vLLM path in this isolated app from reaching a paid provider.
      OPENROUTER_BASE_URL: http://127.0.0.1:1/v1
      PYTHONPATH: /tmp:/workspace/backend
      OUTAGE_PROVIDER_INJECT_VLLM: "true"
    volumes:
      - \${OUTAGE_PROVIDER_SITE_CUSTOMIZE}:/tmp/sitecustomize.py:ro
    depends_on:
      provider-fixture:
        condition: service_started
  provider-fixture:
    image: \${SEEKER_LIVE_BACKEND_IMAGE:-backend-backend:latest}
    entrypoint: ["python", "/tmp/provider_fixture.py"]
    environment:
      OUTAGE_PROVIDER_FIXTURE_PORT: "8765"
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/__fixture/stats', timeout=1)"]
      interval: 1s
      timeout: 2s
      retries: 20
    volumes:
      - \${OUTAGE_PROVIDER_FIXTURE_SCRIPT}:/tmp/provider_fixture.py:ro
EOF

compose=(
    docker compose --project-name "$project" --env-file /dev/null
    -f "$base_compose" -f "$outage_compose" -f "$overlay_compose"
)
cleanup() {
    local rc=$?
    if [[ $rc -ne 0 ]]; then
        echo "[outage-provider] Tail of seeker-api logs ($project):" >&2
        "${compose[@]}" logs --tail=80 seeker-api >&2 || true
        echo "[outage-provider] Local fixture log:" >&2
        "${compose[@]}" logs --tail=40 provider-fixture >&2 || true
    fi
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -rf "$temp_dir"
}
trap cleanup EXIT

cat >"$OUTAGE_PROVIDER_FIXTURE_SCRIPT" <<'PY'
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

counts = {"healthy": 0, "timeout": 0, "refusal": 0}
counts_lock = Lock()

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def _write(self, status, body):
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path != "/__fixture/stats":
            self._write(404, {"error": "not found"})
            return
        with counts_lock:
            snapshot = dict(counts)
        self._write(200, snapshot)

    def do_POST(self):
        # VllmService posts to an absolute /chat/completions path, which drops /v1 from base_url.
        if self.path != "/chat/completions":
            self._write(404, {"error": "not found"})
            return
        size = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(size) or b"{}")
        prompt = "\n".join(
            str(message.get("content", ""))
            for message in request.get("messages", [])
            if isinstance(message, dict)
        )
        mode = next((key for key in ("timeout", "refusal") if f"fixture-{key}" in prompt), "healthy")
        with counts_lock:
            counts[mode] += 1
        if mode == "timeout":
            time.sleep(5)
        if mode == "refusal":
            self._write(200, {"choices": [{"finish_reason": "refusal", "message": {"refusal": "fixture refusal", "content": None}}]})
            return
        count = len(re.findall(r"(?m)^\[\d+\] <clip>", prompt)) or 1
        scores = ",".join("3" for _ in range(count))
        self._write(200, {"choices": [{"finish_reason": "stop", "message": {"content": scores}}]})

ThreadingHTTPServer(("0.0.0.0", int(os.environ["OUTAGE_PROVIDER_FIXTURE_PORT"])), Handler).serve_forever()
PY

# seeker_live_app.py is a deliberately small disposable app and constructs its pipeline
# directly instead of through ServiceContainer. Inject only the real local VllmService into
# that direct constructor so this live route can exercise provider transport behavior.
cat >"$OUTAGE_PROVIDER_SITE_CUSTOMIZE" <<'PY'
import os

if os.environ.get("OUTAGE_PROVIDER_INJECT_VLLM") == "true":
    from app.config import settings
    from services.embedding_service import EmbeddingService
    import services.first_person_pipeline as first_person_pipeline
    from services.first_person_pipeline import FirstPersonPipeline
    from services.vllm_service import VllmService
    from urllib.parse import urlsplit
    import inspect
    import logging

    _provider_diag_logger = logging.getLogger("outage_provider_fixture")

    def _safe_provider_target(service):
        parsed = urlsplit(str(getattr(service, "_base_url", "")))
        if not parsed.hostname:
            return "unavailable"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return f"{parsed.scheme}://{parsed.hostname}:{port}"

    class _DiagnosticProvider:
        """Test-only proxy logging transport class/cause without prompt or response text."""

        def __init__(self, delegate):
            self._delegate = delegate

        def __getattr__(self, name):
            return getattr(self._delegate, name)

        async def generate(self, *args, **kwargs):
            try:
                result = self._delegate.generate(*args, **kwargs)
                return await result if inspect.isawaitable(result) else result
            except Exception as exc:
                cause = exc.__cause__ or exc.__context__
                status = getattr(getattr(cause, "response", None), "status_code", None)
                _provider_diag_logger.error(
                    "scorer transport failed provider=%s target=%s path=/chat/completions "
                    "error=%s cause=%s status=%s",
                    getattr(self._delegate, "provider_name", type(self._delegate).__name__),
                    _safe_provider_target(self._delegate),
                    type(exc).__name__,
                    type(cause).__name__ if cause is not None else "none",
                    status if status is not None else "none",
                )
                raise

    _original_scored_async = first_person_pipeline._relevance_select_scored_async

    async def _diagnostic_scored_async(query, clips, llm_service, *args, **kwargs):
        _provider_diag_logger.warning(
            "scorer selected provider=%s target=%s path=/chat/completions instance=%s",
            getattr(llm_service, "provider_name", type(llm_service).__name__),
            _safe_provider_target(llm_service),
            id(llm_service),
        )
        return await _original_scored_async(
            query, clips, _DiagnosticProvider(llm_service), *args, **kwargs
        )

    first_person_pipeline._relevance_select_scored_async = _diagnostic_scored_async
    first_person_pipeline._relevance_select_scored._async_core = _diagnostic_scored_async

    provider_url = urlsplit(settings.vllm_base_url)
    if (provider_url.hostname, provider_url.port) != ("provider-fixture", 8765):
        raise RuntimeError(
            "outage fixture requires VLLM_BASE_URL=http://provider-fixture:8765"
        )

    _original_init = FirstPersonPipeline.__init__

    def _init_with_local_provider(self, *args, **kwargs):
        local_provider = kwargs.get("llm_service")
        if local_provider is None:
            local_provider = VllmService()
            kwargs["llm_service"] = local_provider
        _original_init(self, *args, **kwargs)
        if self._llm_service is not local_provider:
            raise RuntimeError("FirstPersonPipeline did not retain the local VllmService")
        _provider_diag_logger.warning(
            "pipeline constructed id=%s provider=%s target=%s",
            id(self),
            type(self._llm_service).__name__,
            _safe_provider_target(self._llm_service),
        )

    FirstPersonPipeline.__init__ = _init_with_local_provider

    def _fixture_warm_up(self):
        return None

    def _fixture_encode_single_full(self, _text):
        dense = [0.0] * 1024
        dense[0] = 1.0
        return {"dense": dense, "sparse": {}}

    EmbeddingService.warm_up = _fixture_warm_up
    EmbeddingService.encode_single_full = _fixture_encode_single_full
PY

echo "[outage-provider] Starting isolated data stores ($project)..."
"${compose[@]}" up -d --wait db editorial-integration-rest seeker-redis qdrant memgraph provider-fixture

echo "[outage-provider] Seeding governed synthetic evidence..."
seed_output="$("${compose[@]}" run --rm -T --no-deps --entrypoint python seeker-api \
    /workspace/backend/tests/integration/seed_seeker_live.py seed)"
evidence_ids="$(printf '%s\n' "$seed_output" | python3 -c '
import json, sys
lines = [line.strip() for line in sys.stdin if line.strip()]
payload = next((json.loads(line) for line in reversed(lines) if line.startswith("{")), None)
if not payload:
    raise SystemExit("seeder did not return a JSON manifest")
ids = [str(item["evidence_id"]) for item in payload["clips"]]
print(",".join(ids))
')"

echo "[outage-provider] Starting local seeker-api on 127.0.0.1:$api_port..."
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

cd "$repo_root/backend"
OUTAGE_PROVIDER_PROJECT="$project" \
OUTAGE_PROVIDER_BACKEND_URL="http://127.0.0.1:$api_port" \
OUTAGE_PROVIDER_EVIDENCE_IDS="$evidence_ids" \
OUTAGE_PROVIDER_COMPOSE_FILES="$base_compose:$outage_compose:$overlay_compose" \
    .venv/bin/pytest -q -p no:cacheprovider tests/integration/test_served_chat_memgraph_provider_outages_20261205.py "$@"
