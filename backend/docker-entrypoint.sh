#!/bin/bash
set -e

# Ensure the HuggingFace cache directory exists
mkdir -p /app/.cache

if [ "$(id -u)" -eq 0 ]; then
    echo "Running initialization as root..."

    # Fix permissions for the cache volume (mounted from host)
    chown -R appuser:appuser /app/.cache || echo "Warning: Could not chown /app/.cache"

    # Also fix permissions for the SQLite telemetry DB volume if it exists
    mkdir -p /app/data
    chown -R appuser:appuser /app/data || echo "Warning: Could not chown /app/data"

    # Ensure compliance and audit logs directory is writable by appuser
    mkdir -p /app/logs
    chown -R appuser:appuser /app/logs || echo "Warning: Could not chown /app/logs"
    if [ "${EDITORIAL_MEDIA_ROOT:-}" = "/app/editorial-media" ]; then
        mkdir -p /app/editorial-media/sources /app/editorial-media/artifacts
        chown appuser:appuser /app/editorial-media/artifacts
    fi
else
    echo "Running as non-root user $(id -un); skipping chown operations."
    mkdir -p /app/data
    mkdir -p /app/logs
fi

# Seed /app/model_cache from the copy baked into the image. docker-compose bind-mounts a host
# directory over it; on a clean checkout that directory is empty and the baked models (e.g. the
# MiniLM intent encoder, loaded local_files_only) would be invisible. Never overwrite (-n).
if [ -d /opt/model_cache_seed ] && [ -d /app/model_cache ]; then
    cp -an /opt/model_cache_seed/. /app/model_cache/ 2>/dev/null || echo "Warning: model cache seed copy incomplete"
    if [ "$(id -u)" -eq 0 ]; then
        chown -R appuser:appuser /app/model_cache 2>/dev/null || echo "Warning: Could not chown /app/model_cache" >&2
    fi
fi

# Detect available CPU cores and set worker count
if [ -n "${UVICORN_WORKERS_OVERRIDE}" ] && [ "${UVICORN_WORKERS_OVERRIDE}" -gt 0 ] 2>/dev/null; then
    # Explicit override — use as-is (prod tuning without OOM on dev machines)
    WEB_CONCURRENCY="${UVICORN_WORKERS_OVERRIDE}"
    export WEB_CONCURRENCY
    echo "Using UVICORN_WORKERS_OVERRIDE=${WEB_CONCURRENCY} workers"
elif [ -z "${WEB_CONCURRENCY}" ]; then
    # Auto: ML models are large (~1.4 GB each). Cap at min(CPU cores, 2) to avoid OOM.
    # Scale horizontally with multiple container replicas for higher throughput.
    CPU_CORES=$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 1)
    WEB_CONCURRENCY=$(( CPU_CORES < 2 ? CPU_CORES : 2 ))
    export WEB_CONCURRENCY
    echo "Auto-setting WEB_CONCURRENCY to ${WEB_CONCURRENCY} (detected ${CPU_CORES} CPU cores)"
fi


# Detect if running as root
if [ "$(id -u)" -eq 0 ]; then
    GOSU_PREFIX="gosu appuser"
else
    GOSU_PREFIX=""
fi

# If the command starts with python/uvicorn, inject --workers from WEB_CONCURRENCY
if [[ "$1" == 'python' ]] || [[ "$1" == 'uvicorn' ]]; then
    # Warm the FAQ cache inside the server process (shares its models). A separate
    # warmer process loaded a second model stack and the container was OOM-killed.
    if [ -z "${WARM_CACHE_ON_START:-}" ]; then
        export WARM_CACHE_ON_START=true
    fi

    echo "Starting server with WEB_CONCURRENCY=${WEB_CONCURRENCY} workers..."
    if [ -n "$GOSU_PREFIX" ]; then
        echo "Dropping privileges to appuser..."
    fi

    if [ "${WEB_CONCURRENCY}" -gt 1 ]; then
        # Gunicorn with uvicorn workers for proper process isolation (worker crash
        # doesn't bring down the master; master respawns crashed workers).
        if [ -n "$GOSU_PREFIX" ]; then
            exec gosu appuser gunicorn app.main:app \
                --worker-class uvicorn.workers.UvicornWorker \
                --workers "${WEB_CONCURRENCY}" \
                --bind 0.0.0.0:8000 \
                --timeout 300 \
                --keep-alive 300 \
                --max-requests 1000 \
                --max-requests-jitter 100 \
                --graceful-timeout 60 \
                --preload
        else
            exec gunicorn app.main:app \
                --worker-class uvicorn.workers.UvicornWorker \
                --workers "${WEB_CONCURRENCY}" \
                --bind 0.0.0.0:8000 \
                --timeout 300 \
                --keep-alive 300 \
                --max-requests 1000 \
                --max-requests-jitter 100 \
                --graceful-timeout 60 \
                --preload
        fi
    else
        if [ -n "$GOSU_PREFIX" ]; then
            exec gosu appuser python -m uvicorn app.main:app \
                --host 0.0.0.0 \
                --port 8000 \
                --timeout-keep-alive 300
        else
            exec python -m uvicorn app.main:app \
                --host 0.0.0.0 \
                --port 8000 \
                --timeout-keep-alive 300
        fi
    fi
fi

# Celery worker — drop privileges like uvicorn
if [[ "$1" == 'celery' ]]; then
    echo "Starting Celery worker..."
    if [ -n "$GOSU_PREFIX" ]; then
        echo "Dropping privileges to appuser..."
        exec gosu appuser "$@"
    else
        exec "$@"
    fi
fi

# Fallback: execute any custom command (e.g. pytest, bash)
if [ -n "$GOSU_PREFIX" ]; then
    exec gosu appuser "$@"
else
    exec "$@"
fi
