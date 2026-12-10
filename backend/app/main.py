"""
Mukthi Guru — FastAPI Application Bootstrap

This module is intentionally thin: route groups live in app.api.* modules,
lifespan and middleware wiring live here, and the app is exported as `app`.
"""

import asyncio
import faulthandler
import json
import logging
import re
import warnings

# Suppress QdrantClient UserWarning when API key is used over internal Docker bridge (http://)
warnings.filterwarnings(
    "ignore", category=UserWarning, message=".*Api key is used with an insecure connection.*"
)

faulthandler.enable()
import os
import secrets
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import (
    FastAPI,
    Request,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, Response
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

# Fix import paths — run from backend/ directory
sys.path.insert(0, ".")

# Configure threading limits before importing any heavy numerical libraries.
from app.core.threading_config import configure_threading

configure_threading()

# Optional Python process memory ceiling. Controlled by PYTHON_MEMORY_LIMIT_MB
# (default 6144 = 6GB); set it to 0 to disable. Only effective on Linux.
# Caution (proven 2026-09-26): RLIMIT_DATA counts VIRTUAL private writable
# mappings -- thread stacks and glibc per-thread malloc arenas included -- not
# resident memory. The backend's virtual size runs ~3x its RSS, so a ceiling
# near the container limit fails with "can't start new thread" or MemoryError
# at ~60% real memory use (L-DOCKER-9 recurred at ~30 threads). The container
# cgroup limit is the real memory guard.
try:
    import resource as _resource

    _mb = int(os.environ.get("PYTHON_MEMORY_LIMIT_MB", "6144"))
    if _mb > 0:
        _limit_bytes = _mb * 1024 * 1024
        if hasattr(_resource, "RLIMIT_DATA"):  # also counts private mmaps and thread stacks
            _resource.setrlimit(_resource.RLIMIT_DATA, (_limit_bytes, _limit_bytes))
            logger_tmp = logging.getLogger(__name__)
            logger_tmp.info("Python memory limit set to %dMB via RLIMIT_DATA", _mb)
        elif hasattr(_resource, "RLIMIT_AS"):  # Fallback only
            _resource.setrlimit(_resource.RLIMIT_AS, (_limit_bytes, _limit_bytes))
except (ImportError, ValueError, OSError, AttributeError):
    pass  # Non-fatal: Docker itself provides hard memory limits


# Tenant context is populated per-request via the ``set_tenant_from_request``
# dependency (wired into routers, e.g. app/api/chat.py and app/api/ingest.py).
# There is deliberately no module-level tenant init here — a bare module-level
# call would run without a request and set the wrong tenant.
# Backward-compatible module-level coalescer (tests patch app.main.coalescer).
from app.boot_timing import BootTimer
from app.coalescer import build_coalescer as _build_coalescer
from app.config import settings
from app.context import correlation_id_var, set_request_id
from app.dependencies import async_shutdown, get_container, startup
from app.metrics import REQUEST_COUNT
from app.observability import init_observability
from app.runtime_budget import log_budget_headroom, log_runtime_budget
from app.security_utils import (
    ExponentialBackoffRateLimiter,
    RedisBackedRateLimiter,
    TTLRateLimiter,
    build_csp,
)
from app.telemetry_db import init_telemetry_db
from app.telemetry_sink import SupabaseTelemetrySink, TelemetryWorker
from services.auth_service import get_current_user_from_supabase  # noqa: F401

coalescer = _build_coalescer(redis_url=getattr(settings, "redis_url", None), ttl=60.0)

# Existing routers
from app.api.admin import admin_router
from app.api.admin_video_review import router as admin_video_review_router
from app.api.assistants import router as assistants_router
from app.api.cache_metrics import router as cache_metrics_router
from app.api.cancel_flow import router as cancel_flow_router
from app.api.capabilities import router as capabilities_router

# Newly-extracted route groups
from app.api.chat import router as chat_router
from app.api.compliance import router as compliance_router
from app.api.endpoints.auth import router as auth_router
from app.api.feedback import router as feedback_router
from app.api.healing_course import router as healing_course_router
from app.api.health import router as health_router
from app.api.ingest import router as ingest_router
from app.api.learning_paths import router as learning_paths_router
from app.api.memory import router as memory_router
from app.api.metrics import router as metrics_router
from app.api.organizations import router as organizations_router
from app.api.profile import router as profile_router
from app.api.push import router as push_router
from app.api.retention import router as retention_router
from app.api.ritual import router as ritual_router
from app.api.speech import router as speech_router
from app.api.srs import router as srs_router
from app.api.support import router as support_router
from app.api.teachings import router as teachings_router
from app.api.waitlist import router as waitlist_router
from app.api.whatsapp import router as whatsapp_router
from app.core.limiter import limiter
from routers.notebooks import router as notebooks_router

# Job and trace routers are imported where needed below to avoid
# heavy imports during module load.

telemetry_sink = SupabaseTelemetrySink()
telemetry_worker = TelemetryWorker(telemetry_sink)

logger = logging.getLogger(__name__)

# PII auto-redaction for log output (P1-SEC-3): every message emitted through
# the JSON formatter is scrubbed for emails/phones/IDs/IPs/query params.
from services.pii_scanner import PIIScanner

# === Graceful shutdown in-flight request tracker (R3) ===
_INFLIGHT = 0  # simple int — GIL protects single reads/writes in CPython
# Max seconds to wait for in-flight requests during shutdown. Railway's drain time
# (RAILWAY_DEPLOYMENT_DRAINING_SECONDS) defaults to 0 s, so it must be set per
# service: .railway/railway.ts sets 60 for the backend, a 15 s margin over this
# value (NEW-RW-1, runbook section 8 G-3). If that variable is missing, the old
# deploy is killed before this loop can finish.
_DRAIN_TIMEOUT_S = 45


# Railway documents these level values for single-line JSON logs (docs.railway.com/guides/logs).
_RAILWAY_LEVELS = {
    logging.DEBUG: "debug",
    logging.INFO: "info",
    logging.WARNING: "warn",
    logging.ERROR: "error",
    logging.CRITICAL: "error",
}


class JSONFormatter(logging.Formatter):
    def __init__(self, *args: Any, railway_levels: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # False keeps the historical "INFO"/"WARNING" names byte-identical.
        self._railway_levels = railway_levels

    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        if hasattr(PIIScanner, "redact"):
            msg = PIIScanner.redact(msg)
        else:
            msg = PIIScanner().redact(msg)
        log_obj = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": _RAILWAY_LEVELS.get(record.levelno, "info")
            if self._railway_levels
            else record.levelname,
            "logger": record.name,
            "message": msg,
        }
        # Include correlation ID and request ID if available
        try:
            cid = correlation_id_var.get()
            if cid != "-":
                log_obj["correlation_id"] = cid
                log_obj["request_id"] = cid
        except Exception as _e:
            logger.debug("[startup/shutdown] suppressed non-critical error: %s", _e)
        fields = getattr(record, "mg_fields", None)
        if isinstance(fields, dict):
            # Structured record (the per-turn `answer_outcome`): merge its keys at top level so
            # Railway can query `@outcome:abstained`. The message keeps only the event name,
            # so the line is not doubled in size. Reserved keys are never overwritten. Ids stay
            # unredacted (the phone regex would mangle ~2% of uuids); other strings are scrubbed.
            log_obj["message"] = msg.split(" ", 1)[0]
            for key, value in fields.items():
                if key in ("timestamp", "level", "logger", "message", "correlation_id"):
                    continue
                if isinstance(value, str) and not key.endswith("_id"):
                    value = PIIScanner.redact(value)
                log_obj[key] = value
        if record.exc_info:
            log_obj["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_obj, default=str)


class PIIScrubber(logging.Filter):
    """Defense-in-depth: scrubs record.msg before any handler (even ones that
    bypass JSONFormatter) formats it. Never raises — redaction must not break
    logging."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            redacted = PIIScanner.redact(record.getMessage())
            record.msg = redacted
            record.args = ()
        except Exception as _e:
            logger.debug("[startup/shutdown] suppressed non-critical error: %s", _e)
        return True


handler = logging.StreamHandler()
handler.setFormatter(JSONFormatter(datefmt="%Y-%m-%dT%H:%M:%S%z"))
logging.basicConfig(level=logging.INFO, handlers=[handler])


def install_json_stdout_logging(root: logging.Logger | None = None) -> None:
    """Swap the plain bootstrap handler for the JSON formatter on stdout.

    start_railway.py runs ``basicConfig`` (plain, stderr) before this module is
    imported, so the ``basicConfig`` above is a no-op there and Railway labels every
    line "error" (stderr) with no parseable fields. Only handlers tagged
    ``_mg_bootstrap`` (or this module's own default ``handler``) are removed; a blanket
    ``force=True`` would also close pytest's capture handler. Idempotent.
    """
    root = root or logging.getLogger()
    if any(getattr(h, "_mg_json_stdout", False) for h in root.handlers):
        return
    for existing in list(root.handlers):
        if getattr(existing, "_mg_bootstrap", False) or existing is handler:
            root.removeHandler(existing)
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(JSONFormatter(datefmt="%Y-%m-%dT%H:%M:%S%z", railway_levels=True))
    stdout_handler._mg_json_stdout = True  # type: ignore[attr-defined]
    root.addHandler(stdout_handler)


if settings.log_json_stdout_enabled:
    install_json_stdout_logging()


# Exact logger names LOG_DEBUG_LOGGERS may raise to DEBUG: the first-person modules whose
# DEBUG/INFO lines are audited never to format exception text or content
# (tests/test_debug_logs_no_exception_text_2026_11_28.py keeps this set and that test in sync).
# A parent name such as "services" or "app" would also switch on every unaudited child, so it
# is rejected, never expanded.
DEBUG_LOGGER_ALLOWLIST = frozenset(
    {
        "services.first_person_pipeline",
        "services.first_person_legacy",
        "services.first_person_context_store",
        "services.first_person_context_harness",
        "services.first_person_judge",
        "app.pipeline.stages.first_person_bridge",
    }
)


def apply_debug_loggers(spec: str) -> tuple[list[str], int]:
    """Set the named audited loggers to DEBUG (LOG_DEBUG_LOGGERS).

    Returns ``(applied names, ignored count)``. Anything outside ``DEBUG_LOGGER_ALLOWLIST``
    is ignored. An empty spec changes nothing.
    """
    applied: list[str] = []
    ignored = 0
    for raw in (spec or "").split(","):
        name = raw.strip()
        if not name:
            continue
        if name in DEBUG_LOGGER_ALLOWLIST:
            logging.getLogger(name).setLevel(logging.DEBUG)
            applied.append(name)
        else:
            ignored += 1
    return applied, ignored


if settings.log_debug_loggers:
    _debug_applied, _debug_ignored = apply_debug_loggers(settings.log_debug_loggers)
    logging.getLogger(__name__).info(
        "DEBUG logging enabled for %d audited logger(s) (%s); %d name(s) ignored (not on the allowlist)",
        len(_debug_applied),
        ",".join(_debug_applied),
        _debug_ignored,
    )
# sentence-transformers prints a tqdm "Batches" bar on every encode/predict while its
# logger is at INFO (L-04: 221 non-JSON lines in one graded run).
logging.getLogger("sentence_transformers").setLevel(logging.WARNING)


def route_uvicorn_access_through_json() -> None:
    """Send uvicorn's access lines through the root JSON handler.

    uvicorn installs its own plain-text handler on ``uvicorn.access`` before the
    app is imported. The AUDIT middleware skips health/metrics, so the access
    log is not a pure duplicate; keep it but make it JSON (and PII-scrubbed).
    """
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = True
    if settings.log_json_stdout_enabled:
        # uvicorn's default LOGGING_CONFIG gives `uvicorn` (and so `uvicorn.error`) its own
        # stderr handler with propagate=False: startup lines and "Exception in ASGI
        # application" tracebacks would bypass the JSON root handler entirely.
        for name in ("uvicorn", "uvicorn.error"):
            lg = logging.getLogger(name)
            lg.handlers.clear()
            lg.propagate = True


route_uvicorn_access_through_json()

# Defense in depth: PIIScrubber on the root logger AND on its handlers.
# Logger-level filters only run for records emitted by that logger itself, so
# the handler-level filter is what actually scrubs records from child loggers
# (e.g. app.*) before any handler — including ones that bypass JSONFormatter —
# formats them.
logging.getLogger().addFilter(PIIScrubber())
for _hdlr in logging.getLogger().handlers:
    _hdlr.addFilter(PIIScrubber())


# === NodeObserver wiring (called during startup) ===

# Module-level declaration so mypy can track the type of the `global` name
# assigned inside _register_node_observers() below (new mypy error found
# 2026-09-19: the previous undeclared `global _node_observers` worked fine at
# runtime -- Python creates the module attribute on first assignment -- but
# mypy has no annotation to check it against).
_node_observers: list = []


def _register_node_observers() -> None:
    """
    Wire NodeObserver instances for the RAG pipeline.

    MetricsObserver and LoggingObserver are registered globally so that
    any NodeCommand execution emits telemetry automatically.
    This is a no-op if NodeRegistry has not been populated yet.
    """
    try:
        from rag.telemetry_observer import LoggingObserver, MetricsObserver, SelfCorrectionObserver

        # Register observers globally (used at node-execution time)
        global _node_observers
        _node_observers = [
            MetricsObserver(),
            LoggingObserver(),
            SelfCorrectionObserver(max_retries=3),
        ]
        logger.info(f"Registered {len(_node_observers)} NodeObserver(s) for pipeline telemetry")
    except Exception as exc:
        logger.warning(f"NodeObserver wiring skipped: {exc}")


def _wire_graph_observers() -> None:
    """
    Attach registered observers to compiled LangGraph nodes.

    This is a best-effort wiring that maps the GraphState keys back to
    NodeCommand wrappers so observers can fire for each graph step.
    Observers are stored in the module-level _node_observers list from
    _register_node_observers() and consumed by Command wrappers at runtime.
    """
    try:
        from rag.node_registry import registry

        node_names = registry.list()
        # Wiring is lazy — see rag.node_command for observer dispatch
        logger.info(f"Graph observers wired for {len(node_names)} registered node(s)")
    except Exception as exc:
        logger.warning(f"Graph observer wiring skipped: {exc}")


# === Startup state (checked by health endpoint) ===
_startup_complete = False
_startup_error: str | None = None


def _get_qdrant_service_client(container) -> object | None:
    """Get the raw Qdrant gRPC/REST client from QdrantService."""
    _qdrant_svc = getattr(container, "qdrant", None)
    if _qdrant_svc and hasattr(_qdrant_svc, "_client"):
        return _qdrant_svc._client
    return None


# P5: required Neo4j uniqueness constraints — must match the _migrations list
# in backend/app/db/seed_ontology.py. Unconstrained concurrent MERGE is
# check-then-create and produces duplicate nodes (neo4j/neo4j#13841).
REQUIRED_NEO4J_CONSTRAINTS: tuple[str, ...] = (
    "UNIQUE_TEACHER_NAME",
    "UNIQUE_CONCEPT_NAME",
    "UNIQUE_PRACTICE_NAME",
    "UNIQUE_USER_ID",
    "UNIQUE_GLOBALMEMORY_ID",
    "UNIQUE_SEEKERTURN_ID",
    "UNIQUE_GURUTEACHING_NAME",
    "UNIQUE_GURURESPONSE_ID",
    "UNIQUE_STATE_NAME",
    "UNIQUE_INFERENCEACTIVITY_ID",
    "UNIQUE_SOFTWAREAGENT_ID",
    "UNIQUE_WISDOMCHUNK_ID",
)


# (label, property) each required constraint maps to, mirroring
# seed_ontology.py's migrations. Memgraph's `SHOW CONSTRAINT INFO` drops
# constraint names entirely (unlike Neo4j's `SHOW CONSTRAINTS YIELD name`) —
# `CREATE CONSTRAINT <name> ... FOR (t:Label) REQUIRE t.prop IS UNIQUE` is
# accepted (with a warning) but the name is discarded, so identity has to be
# matched by (label, property) instead.
_CONSTRAINT_LABEL_PROPERTY: dict[str, tuple[str, str]] = {
    "UNIQUE_TEACHER_NAME": ("Teacher", "name"),
    "UNIQUE_CONCEPT_NAME": ("Concept", "name"),
    "UNIQUE_PRACTICE_NAME": ("Practice", "name"),
    "UNIQUE_USER_ID": ("User", "id"),
    "UNIQUE_GLOBALMEMORY_ID": ("GlobalMemory", "id"),
    "UNIQUE_SEEKERTURN_ID": ("SeekerTurn", "turn_id"),
    "UNIQUE_GURUTEACHING_NAME": ("GuruTeaching", "name"),
    "UNIQUE_GURURESPONSE_ID": ("GuruResponse", "artifact_id"),
    "UNIQUE_STATE_NAME": ("State", "name"),
    "UNIQUE_INFERENCEACTIVITY_ID": ("InferenceActivity", "activity_id"),
    "UNIQUE_SOFTWAREAGENT_ID": ("SoftwareAgent", "agent_id"),
    "UNIQUE_WISDOMCHUNK_ID": ("WisdomChunk", "chunk_id"),
}


def assert_neo4j_constraints_ready(driver) -> None:
    """P5 startup readiness assert: required Memgraph uniqueness constraints exist.

    Strictly read-only — runs SHOW CONSTRAINT INFO and never creates anything
    (startup schema mutations live in the standalone maintenance runner;
    see the read-only invariant below). Raises RuntimeError listing missing
    constraints when connected but incomplete, which the lifespan wrapper
    converts to startup_error (not-ready). Returns silently when the driver
    is unavailable or unreachable — that is degraded mode, reported by the
    neo4j health check, not a constraint violation.

    Uses Memgraph's `SHOW CONSTRAINT INFO`, not Neo4j's `SHOW CONSTRAINTS` —
    the stack migrated to Memgraph (see CLAUDE.md) and Memgraph rejects the
    Neo4j syntax, which previously made this assert always fail open.
    """
    if driver is None:
        logger.warning("Neo4j constraint assert skipped: driver unavailable (degraded mode)")
        return
    try:
        with driver.session() as session:
            records = session.run("SHOW CONSTRAINT INFO")
            present = {
                (r["label"], tuple(r["properties"]))
                for r in records
                if r.get("label") and r.get("properties")
            }
    except Exception as exc:
        logger.warning("Neo4j constraint assert skipped: SHOW CONSTRAINT INFO failed: %s", exc)
        return
    missing = [
        n
        for n in REQUIRED_NEO4J_CONSTRAINTS
        if (
            _CONSTRAINT_LABEL_PROPERTY[n][0],
            (_CONSTRAINT_LABEL_PROPERTY[n][1],),
        )
        not in present
    ]
    if missing:
        raise RuntimeError(
            "Neo4j/Memgraph uniqueness constraints missing: "
            + ", ".join(missing)
            + ". Run the maintenance runner before serving traffic; "
            "unconstrained concurrent MERGE produces duplicate nodes."
        )
    logger.info(
        "Neo4j constraint assert OK: %d/%d required constraints present",
        len(REQUIRED_NEO4J_CONSTRAINTS) - len(missing),
        len(REQUIRED_NEO4J_CONSTRAINTS),
    )


async def _background_startup_body(container, fastapi_app) -> None:
    """Run deferred initialization (ontology seeding, queues, telemetry).

    Called inline from lifespan before yield, wrapped in asyncio.wait_for(180s).
    """
    import app.dependencies as _app_deps

    # Advisory-only: warn if Qdrant server predates sparse-vector support (>= 1.8)
    try:
        from app.qdrant_version_check import check_qdrant_version

        _vclient = _get_qdrant_service_client(container)
        if _vclient:
            check_qdrant_version(_vclient)
    except Exception as e:
        logger.info(f"Lifespan: Qdrant version check skipped (non-critical): {e}")

    # Startup is strictly read-only: schema mutations and migrations are handled
    # via the standalone maintenance runner (backend/migrations/maintenance_runner.py).

    # P5 readiness assert: fail loud (not-ready) when Neo4j is reachable but
    # required uniqueness constraints are missing. Assert only — never create.
    assert_neo4j_constraints_ready(getattr(container, "neo4j_driver", None))

    # Retrieval-index compatibility contract. A reachable Qdrant collection is
    # not proof that its vectors were built with this encoder/chunker/corpus.
    # The explicit publication record is per collection and contains no corpus
    # text. Enforcement is enabled only after the release runbook has published
    # the first contract; then a missing or incompatible record fails startup.
    logger.info("Lifespan: checking published retrieval-index contract...")
    try:
        import json as _json

        from app.index_fingerprint import IndexFingerprintError, build_index_fingerprint

        _collection = getattr(getattr(container, "qdrant", None), "_collection", None)
        _collection = str(_collection or getattr(settings, "qdrant_collection", "unknown"))
        _contract = build_index_fingerprint(settings, collection=_collection)
        _fp_redis_key = f"retrieval_index_contract:{_collection}"
        _enforce_contract = bool(getattr(settings, "index_contract_enforcement_enabled", False))
        _enforce_publication = bool(
            getattr(settings, "corpus_publication_enforcement_enabled", False)
        )

        # Redis is the durable cross-deploy publication store. A Redis outage
        # leaves the publication unverified.
        _stored_contract = None
        try:
            import redis as _redis_lib

            _r = _redis_lib.Redis.from_url(
                settings.redis_url, socket_timeout=3, socket_connect_timeout=3
            )
            _stored_raw = _r.get(_fp_redis_key)
            if isinstance(_stored_raw, (bytes, bytearray, str)) and _stored_raw:
                _stored_contract = _json.loads(_stored_raw)
        except Exception as _e:
            logger.debug(
                "Lifespan: retrieval-index publication unavailable (%s)", type(_e).__name__
            )

        if _stored_contract is not None:
            try:
                if "publication" in _stored_contract or "index_contract" in _stored_contract:
                    from app.corpus_publication import validate_publication_record

                    validate_publication_record(_stored_contract, _contract)
                else:
                    _contract.assert_matches(_stored_contract)
                    if _enforce_publication:
                        raise RuntimeError(
                            "legacy index contract cannot satisfy corpus publication enforcement"
                        )
                logger.info(
                    "Lifespan: retrieval-index contract OK (%s, %s)",
                    _collection,
                    _contract.digest[:12],
                )
                if _enforce_publication:
                    from app.corpus_publication import verify_publication_manifest_exists

                    verify_publication_manifest_exists(
                        getattr(settings, "default_corpus_id", "askmukthiguru")
                    )
            except IndexFingerprintError as _contract_error:
                _message = (
                    f"Retrieval index '{_collection}' is incompatible with the active "
                    f"configuration: {_contract_error}. Re-publish only after a complete, "
                    "validated re-index."
                )
                if _enforce_contract or _enforce_publication:
                    raise RuntimeError(_message) from _contract_error
                logger.critical(_message)
        else:
            if _enforce_contract or _enforce_publication:
                raise RuntimeError(
                    f"Retrieval index '{_collection}' has no published compatibility contract. "
                    "Run the controlled publication step before enabling this release."
                )
            # Enforcement is disabled (opt-in): degraded to debug so routine
            # production startups don't surface a WARNING for a known-intended state.
            logger.debug(
                "Lifespan: no published retrieval-index contract for %s; "
                "enforcement is disabled — publish to Redis to enable validation",
                _collection,
            )
    except Exception as e:
        if bool(
            getattr(settings, "index_contract_enforcement_enabled", False)
            or getattr(settings, "corpus_publication_enforcement_enabled", False)
        ):
            raise
        logger.warning(f"Lifespan: retrieval-index contract check error (non-critical): {e}")

    # Verify reranker model is cached (fail fast on cold start to surface missing models).
    # In QUANTIZED_ONLY / onnx_int8 mode the PyTorch CrossEncoder is intentionally absent;
    # check the ONNX reranker path (HF_HOME hub snapshot) instead.
    logger.info("Lifespan: verifying reranker model availability...")
    try:
        import os as _os

        _reranker_backend = settings.reranker_backend
        _quantized_only = settings.quantized_only
        _hf_home = settings.hf_home
        _model_cache = settings.sentence_transformers_home or "/app/.cache/sentence_transformers"

        if _reranker_backend == "onnx_int8" or _quantized_only:
            # ONNX INT8 path: snapshot lives under HF_HOME/hub/models--temsa--mmarco-...
            _onnx_reranker_id = getattr(
                settings,
                "reranker_onnx_model",
                "temsa/mmarco-mMiniLMv2-L12-H384-v1-onnx-cpu-qint8",
            )
            _onnx_path = _os.path.join(
                _hf_home, "hub", "models--" + _onnx_reranker_id.replace("/", "--")
            )
            if _os.path.isdir(_onnx_path):
                logger.info(
                    "Lifespan: ONNX reranker %s found in HF hub cache — OK", _onnx_reranker_id
                )
            else:
                logger.warning(
                    "Lifespan: ONNX reranker %s NOT in cache at %s — will download on first use",
                    _onnx_reranker_id,
                    _onnx_path,
                )
        else:
            _reranker_model = getattr(
                settings, "reranker_model_cpu", "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
            )
            # sentence_transformers uses slash→underscore or slash→doubleunderscore naming
            _model_dir = _os.path.join(_model_cache, _reranker_model.replace("/", "_"))
            _alt_model_dir = _os.path.join(_model_cache, _reranker_model.replace("/", "__"))
            if _os.path.isdir(_model_dir) or _os.path.isdir(_alt_model_dir):
                logger.info("Lifespan: reranker model %s found in cache — OK", _reranker_model)
            else:
                logger.warning(
                    "Lifespan: reranker model %s NOT in cache at %s — will download on first use",
                    _reranker_model,
                    _model_cache,
                )
    except Exception as e:
        logger.warning("Lifespan: reranker cache check error (non-critical): %s", e)

    # Pre-warm LettuceDetect if enabled to prevent 20s cold-start latency spike on first user turn
    if getattr(settings, "lettucedetect_enabled", False) and getattr(
        container, "lettuce_detect", None
    ):
        try:
            logger.info("Lifespan: pre-warming LettuceDetect model...")
            await asyncio.to_thread(container.lettuce_detect._load_real_detector)
            logger.info("Lifespan: LettuceDetect model pre-warmed — OK")
        except Exception as e:
            logger.warning(f"Lifespan: LettuceDetect pre-warming skipped (non-critical): {e}")

    # Observability tracing (OpenTelemetry + Jaeger)

    logger.info("Lifespan: about to init observability...")
    init_observability(fastapi_app)
    logger.info("Lifespan: observability done")

    # Schedule recurring jobs
    logger.info("Lifespan: about to start scheduler...")
    try:
        from infrastructure.scheduler import shutdown_scheduler, start_scheduler

        start_scheduler()
        fastapi_app.state.scheduler_shutdown = shutdown_scheduler
        logger.info("Lifespan: scheduler started")
    except Exception as e:
        logger.warning(f"Failed to initialize APScheduler: {e}")

    # Start Telemetry Background Worker
    logger.info("Lifespan: about to start telemetry worker...")
    telemetry_worker.start()
    logger.info("Lifespan: telemetry worker started")

    # Config Watcher
    logger.info("Lifespan: about to start config watcher...")
    from services.config_watcher import start_config_watcher

    await start_config_watcher()
    logger.info("Lifespan: config watcher started")

    # Start Job Queue workers
    if getattr(container, "job_queue", None):
        try:
            from app.orchestrator import queue_worker_factory

            logger.info(f"About to start JobQueue: job_queue={container.job_queue!r}")
            await container.job_queue.start(queue_worker_factory)
            logger.info("JobQueue workers started")
        except Exception as e:
            logger.warning(f"Failed to start JobQueue workers: {e}")

    # Start LLM Queue
    if getattr(container, "llm_queue", None):
        try:
            await container.llm_queue.start()
            logger.info("LLMQueue started")
        except Exception as e:
            logger.warning(f"Failed to start LLMQueue: {e}")

    # Start Request Queue
    if getattr(container, "request_queue", None):
        try:
            await container.request_queue.start()
            logger.info("RequestQueue started")
        except Exception as e:
            logger.warning(f"Failed to start RequestQueue: {e}")

    # Embedding warm-up canary — fires the ONNX model cold-start cost at deploy time,
    # not on the first user request. Also validates the dimension contract before traffic.
    try:
        if getattr(container, "embedding", None):
            _t0 = time.time()
            _test_vec = await asyncio.to_thread(
                container.embedding.encode_single, "consciousness stillness awareness"
            )
            _latency_ms = int((time.time() - _t0) * 1000)
            _dim = len(_test_vec) if hasattr(_test_vec, "__len__") else -1
            if _dim != settings.embedding_dimension:
                logger.error(
                    "EMBEDDING DIMENSION MISMATCH: got %d, expected %d — "
                    "Qdrant dense search will fail. Check HF_REVISION and ONNX model pin.",
                    _dim,
                    settings.embedding_dimension,
                )
                _app_deps.startup_error = (
                    f"Embedding dimension mismatch: got {_dim}, expected "
                    f"{settings.embedding_dimension} — Qdrant dense search will fail"
                )
            else:
                logger.info("Embedding warm-up OK: dim=%d, latency=%dms", _dim, _latency_ms)
        else:
            logger.warning("Embedding service not available for warm-up canary")
    except Exception as _warmup_err:
        logger.warning("Embedding warm-up canary failed (non-fatal): %s", _warmup_err)

    # Reranker warm-up — RerankerService.warm_up() previously existed but was
    # never called anywhere, so the FlashRank/CrossEncoder model lazy-loaded
    # on the first real request instead, unlike embedding and LettuceDetect
    # which both warm here already. The reranker instance lives as a
    # module-level global in rag.nodes._services, set by init_services()
    # during the graph build in ContainerBuilder._build_graphs() (runs
    # synchronously before lifespan reaches this point), not on
    # ServiceContainer itself. Non-fatal, matching the pattern above: a
    # warm-up failure must not block startup, and the service still
    # lazy-loads on demand if this does not run.
    try:
        import rag.nodes._services as _rag_node_services

        _reranker_svc = _rag_node_services._reranker
        if _reranker_svc is not None:
            _t0 = time.time()
            await asyncio.to_thread(_reranker_svc.warm_up)
            logger.info("Reranker warm-up complete: latency=%dms", int((time.time() - _t0) * 1000))
        else:
            logger.warning("Reranker service not available for warm-up canary")
    except Exception as _reranker_warmup_err:
        logger.warning("Reranker warm-up canary failed (non-fatal): %s", _reranker_warmup_err)

    # Intent-model warm-up canary — the classifier is otherwise lazy-loaded on
    # the first non-English/keyword-miss query. Prewarm with a native Indic
    # sample so the first user request does not absorb model initialization.
    try:
        from rag.nodes.on_device_intent import classify_with_reason

        _t0 = time.time()
        _intent_probe = await asyncio.to_thread(classify_with_reason, "शांति क्या है?")
        logger.info(
            "On-device intent warm-up complete: result=%s latency=%dms",
            _intent_probe[0] if _intent_probe else "none",
            int((time.time() - _t0) * 1000),
        )
    except Exception as _intent_warmup_err:
        logger.warning("On-device intent warm-up failed (non-fatal): %s", _intent_warmup_err)

    # Semantic-router warm-up canary — its first classify_with_score call may
    # initialize a model/embedding path lazily and previously added an observed
    # multi-second graph-selection tail to the first short Indic request. Warm
    # it during deployment while preserving the existing router policy; failures
    # remain non-fatal and fall back to the current routing path.
    try:
        semantic_router = getattr(container, "semantic_router", None)
        if getattr(settings, "use_semantic_router", True) and semantic_router is not None:
            _t0 = time.time()
            _semantic_probe = await asyncio.to_thread(
                semantic_router.classify_with_score, "What is meditation?"
            )
            logger.info(
                "Semantic-router warm-up complete: tier=%s confidence=%s latency=%dms",
                _semantic_probe[0]
                if isinstance(_semantic_probe, tuple) and _semantic_probe
                else "none",
                _semantic_probe[1]
                if isinstance(_semantic_probe, tuple) and len(_semantic_probe) > 1
                else "none",
                int((time.time() - _t0) * 1000),
            )
    except Exception as _semantic_warmup_err:
        logger.warning("Semantic-router warm-up failed (non-fatal): %s", _semantic_warmup_err)

    # LettuceDetect warm-up. The real NLI detector (ModernBERT) lazy-loads on
    # the FIRST score_faithfulness call, and that first call was measured at
    # 7945ms against `faithfulness_verification_timeout` (default 8.0s) on
    # 2026-09-17 -- so the very first request after a deploy could blow its own
    # faithfulness budget and fall back to the heuristic. That is the
    # anti-hallucination gate degrading at exactly the moment the container is
    # coldest, silently. Paying the load here, before traffic, removes the race
    # for every worker. Non-fatal: a warm-up failure must never block startup,
    # and the scorer still lazy-loads on demand if this does not run.
    try:
        if getattr(settings, "lettucedetect_enabled", False):
            from services.lettuce_detect_service import LettuceDetectService

            _t0 = time.time()
            _ld = LettuceDetectService(embedder=getattr(container, "embedding", None))
            await asyncio.to_thread(_ld._load_real_detector)
            logger.info(
                "LettuceDetect warm-up complete: latency=%dms", int((time.time() - _t0) * 1000)
            )
    except Exception as _lettuce_warmup_err:
        logger.warning("LettuceDetect warm-up failed (non-fatal): %s", _lettuce_warmup_err)

    # Second Brain vault key check. Found 2026-09-18 ruthless audit
    # (AMK-B-007): BRAIN_KEK being unset took the entire feature down with a
    # generic 500 on every vault call, discoverable only by a user hitting
    # it -- there was no startup signal at all. This can't be a hard crash
    # (Second Brain is one feature among many; taking down chat because a
    # vault key is missing would trade a contained failure for a total one),
    # but it must be loud and immediate, not silent-until-a-user-complains.
    try:
        from services.second_brain.crypto import derive_server_kek

        # brain_kek is declared Optional[str] (app/config.py) -- never a
        # SecretStr -- so no .get_secret_value() unwrap is needed here.
        _kek_val = settings.brain_kek
        if not _kek_val:
            logger.warning(
                "STARTUP: BRAIN_KEK is not set -- Second Brain vault provisioning will fail "
                "with a 500 for every user until this is configured."
            )
        else:
            derive_server_kek(str(_kek_val))
            logger.info("Second Brain vault key check: OK")
    except Exception as _brain_kek_err:
        logger.warning(
            "STARTUP: BRAIN_KEK is set but invalid (%s) -- Second Brain vault provisioning "
            "will fail with a 500 for every user until this is fixed.",
            _brain_kek_err,
        )

    # Reclaim startup memory: garbage collect and release glibc arena pages back to OS
    try:
        import gc

        gc.collect()
        import ctypes

        _libc = ctypes.CDLL("libc.so.6")
        if hasattr(_libc, "malloc_trim"):
            _libc.malloc_trim(0)
        logger.info("Lifespan: post-warmup memory trim complete (released to OS)")
    except (OSError, AttributeError):  # no libc.so.6 (non-glibc host): skip the trim
        logger.debug("Lifespan: malloc_trim unavailable", exc_info=True)

    _app_deps.startup_complete = True
    logger.info("=== Mukthi Guru Backend Ready ===")

    # First-person retrieval canary: warms the retrieval path the warm-ups above leave cold
    # (context-store retrieval, candidate expansion, Memgraph driver, OKF matrix); the first
    # seeker request used to pay 23-29 s for it. LAST step, after startup_complete, as its own
    # task: nothing it raises can fail startup or chat readiness (app/fp_startup_canary.py).
    from app.fp_startup_canary import schedule_first_person_retrieval_canary

    schedule_first_person_retrieval_canary(container, fastapi_app.state)


# === Lifespan (startup/shutdown) ===


def check_startup_posture(s: Any) -> list[str]:
    """Blocking startup problems for the effective configuration (DS-12).

    Pure function over the settings object so each unsafe configuration has
    a fast unit test. The Settings-level validators enforce the same rules
    at construction; this is the startup-level backstop with messages naming
    the deployment fix, evaluated first in lifespan().
    """
    problems: list[str] = []
    if not getattr(s, "is_production", False):
        return problems
    if str(getattr(s, "environment", "") or "").strip().lower() not in {"production", "staging"}:
        problems.append(
            "ENVIRONMENT is not production or staging on a production boot — set "
            "ENVIRONMENT=production (Railway) or staging."
        )
    # NEW-AI-3 (AI-013): an empty scorer model silently uses the provider's default
    # generation model, which is not the measured relevance scorer. Named in
    # production, or startup stops.
    if (
        getattr(s, "first_person_route_enabled", False)
        and getattr(s, "first_person_relevance_gate_enabled", False)
        and not str(getattr(s, "first_person_relevance_model", "") or "").strip()
    ):
        problems.append(
            "FIRST_PERSON_RELEVANCE_MODEL is empty: set the relevance scorer model "
            "(it must also be allowed by OPENROUTER_EXTRA_ALLOWED_MODELS)."
        )
    return problems


def check_rights_register_startup(s: Any) -> list[str]:
    """T3-01 (DATA-02): in production a missing/empty rights register is fatal.

    Without it every clip resolves to "unverified" and the system abstains
    silently. Pure function so it has a fast unit test.
    """
    if not getattr(s, "is_production", False):
        return []
    from services.first_person_serving_contract import rights_register_status

    status = rights_register_status()
    if not status["present"]:
        return ["rights register is missing or unreadable in the serving image."]
    if status["asset_count"] <= 0:
        return ["rights register is empty (0 assets)."]
    return []


def _raise_if_startup_posture_unsafe() -> None:
    problems = check_startup_posture(settings)
    problems += check_rights_register_startup(settings)
    if problems:
        raise RuntimeError("Refusing to start unsafe posture: " + "; ".join(problems))


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("=== Starting Mukthi Guru Backend ===")
    # NEW-RW-8: measure each boot phase and log one "Boot timing:" line, so the
    # first Railway deploy shows how much of the 330 s healthcheck is used (R-5).
    timer = BootTimer()
    timer.start()

    # DS-12: fail-closed startup checks run FIRST, as small named functions —
    # never buried in the 400-line background body below. Each unsafe
    # configuration stops startup here with a message naming the fix.
    _raise_if_startup_posture_unsafe()

    # 1. Initialize telemetry DB (Supabase — single operational DB)
    await init_telemetry_db()

    # 2. Create service container (fast, synchronous — no network calls beyond Qdrant handshake)
    startup()
    container = get_container()
    from app import dependencies as app_dependencies

    app_dependencies.startup_complete = False
    app_dependencies.startup_error = None

    # Validate release manifest readiness
    from app.release_manifest import get_release_manifest, validate_release_manifest

    validate_release_manifest()
    logger.info(
        "Lifespan: release manifest validated (release_id=%s)", get_release_manifest().release_id
    )

    # Restore fence (section 26.5.6, finding a): a Postgres snapshot restored
    # while its fence row said 'clear' would serve erased data. Compare the DB
    # receipt ledger with the external Redis mark and fence automatically when
    # the DB is behind. Never fails startup: crisis help must stay up, and the
    # per-request fence still enforces whatever state this leaves.
    try:
        from services.personalization.restore_fence import auto_fence_if_ledger_behind

        _fence_outcome = await asyncio.to_thread(
            auto_fence_if_ledger_behind,
            getattr(container, "supabase_client", None),
            getattr(settings, "redis_url", None),
        )
        log_fn = logger.warning if _fence_outcome == "fenced" else logger.info
        log_fn("Lifespan: restore fence ledger check -> %s", _fence_outcome)
    except Exception as exc:
        logger.error(
            "Lifespan: restore fence ledger check could not run (%s); rollback undetected",
            type(exc).__name__,
        )

    # Loud, immediate signal if BRAIN_KEK no longer unwraps the vault keys already stored
    # (a swapped key makes every vault call a 500). Log-only: chat must not go down for it.
    try:
        _second_brain = getattr(container, "second_brain", None)
        if _second_brain is not None:
            _checked, _failed = await _second_brain.check_kek_against_stored_keys()
            if _failed:
                logger.error(
                    "STARTUP: BRAIN_KEK cannot unwrap %d of %d stored vault keys -- every Second "
                    "Brain call for those users will fail. Restore the original key or re-wrap "
                    "with scripts/ops/rotate_brain_kek.py (docs/SECOND_BRAIN.md).",
                    _failed,
                    _checked,
                )
            else:
                logger.info("Second Brain: BRAIN_KEK unwraps all %d stored vault keys", _checked)
    except Exception as _kek_check_err:
        logger.warning(
            "STARTUP: could not verify BRAIN_KEK against stored vault keys: %s", _kek_check_err
        )

    # First-person is a rights-sensitive, calibrated route. In production,
    # refuse to accept traffic unless its release contract is complete.
    from services.first_person_release import validate_first_person_production_contract

    validate_first_person_production_contract(settings, get_release_manifest())

    # B4: the legacy clip store and the fp-context store must never share a
    # collection, and neither may point at a collection whose payload schema it
    # cannot read. The check is offline and deterministic (a declared contract
    # file), so it never depends on Qdrant being up at boot. In production an
    # unsafe configuration stops the process; elsewhere it stops the process
    # only when the affected path is enabled, and the affected route refuses to
    # serve instead of reading the wrong schema.
    from services.first_person_serving_contract import (
        assert_startup_safe,
        load_contract_cached,
        validate_serving_contract,
    )

    try:
        _fp_contract = load_contract_cached()
        _fp_report = validate_serving_contract(
            contract=_fp_contract,
            legacy_collection=str(getattr(settings, "first_person_collection", "") or ""),
            context_collection=str(getattr(settings, "first_person_context_collection", "") or ""),
            context_harness_enabled=bool(
                getattr(settings, "first_person_context_harness_enabled", False)
            ),
            legacy_route_enabled=bool(getattr(settings, "first_person_route_enabled", True)),
            context_terminal_enabled=(
                getattr(settings, "first_person_context_terminal_enabled", False) is True
            ),
            active_collection=str(getattr(settings, "first_person_active_collection", "") or ""),
            embedding_model=str(getattr(settings, "embedding_model", "") or ""),
            embedding_dimension=int(getattr(settings, "embedding_dimension", 0) or 0),
        )
    except Exception as exc:  # noqa: BLE001 - a broken contract must fail closed
        logger.error("Lifespan: first-person serving contract unreadable: %s", exc)
        if getattr(settings, "is_production", False):
            raise
        _fp_report = None

    if _fp_report is not None:
        for _warning in _fp_report.warnings:
            if "v10-only mode" in _warning:
                logger.info("Lifespan: first-person serving contract: %s", _warning)
            else:
                logger.warning("Lifespan: first-person serving contract warning: %s", _warning)
        for _error in _fp_report.errors:
            logger.error("Lifespan: first-person serving contract error: %s", _error)
        assert_startup_safe(
            _fp_report,
            is_production=bool(getattr(settings, "is_production", False)),
            legacy_route_enabled=bool(getattr(settings, "first_person_route_enabled", True)),
            context_harness_enabled=bool(
                getattr(settings, "first_person_context_harness_enabled", False)
            ),
            context_terminal_enabled=(
                getattr(settings, "first_person_context_terminal_enabled", False) is True
            ),
            serving_posture=str(getattr(settings, "first_person_serving_posture", "") or ""),
        )
        logger.info(
            "Lifespan: first-person serving contract checked (legacy=%s ok=%s context=%s ok=%s)",
            _fp_report.legacy_collection,
            _fp_report.legacy_ok,
            _fp_report.context_collection or "<none>",
            _fp_report.context_ok,
        )

    # Safety assertion: semantic cache similarity floor must not drop below 0.92 in production
    cache_similarity = getattr(settings, "semantic_cache_similarity", 0.92)
    if cache_similarity < 0.92:
        msg = (
            f"semantic_cache_similarity={cache_similarity} is below the 0.92 correctness floor. "
            "Below 0.92 dissimilar queries false-hit and serve incorrect answers."
        )
        logger.error("Startup safety assertion failed: %s", msg)
        # Review 2026-10-14: key off production mode, not the environment
        # NAME — an ENVIRONMENT=test value paired with IS_PRODUCTION=true
        # must not dodge the floor. (Test suite runs IS_PRODUCTION=false.)
        if settings.is_production:
            raise RuntimeError(msg)

    # Register a global shutdown_scheduler noop so cleanup always works
    def shutdown_scheduler():
        return None

    # 3. Initialize LightRAG inline with timeout (critical for answer quality)
    timer.record("pre_lightrag", timer.total_seconds())
    try:
        logger.info("Lifespan: initializing LightRAG (timeout 120s)...")
        with timer.phase("lightrag_init", budget_s=120):
            await asyncio.wait_for(container.lightrag.initialize(), timeout=120)
        logger.info("Lifespan: LightRAG initialized")
    except TimeoutError:
        timer.mark_last("timeout")
        logger.warning("Lifespan: LightRAG init timed out — degraded mode")
    except Exception as e:
        logger.warning(f"Lifespan: LightRAG init failed — {e}")

    # Wire NodeObservers (sync, fast)
    _register_node_observers()

    # 4. Run remaining background init inline with timeout
    # The start_railway.py wrapper returns 200 for /api/healthz for _GRACE_SECONDS
    # (180 s, then real state until the 330 s deploy healthcheckTimeout in
    # .railway/railway.ts) so Railway won't kill us during init. The /api/health endpoint returns
    # ready:false until startup_complete=True at the end of this block.
    try:
        with timer.phase("background_init", budget_s=180):
            await asyncio.wait_for(_background_startup_body(container, app), timeout=180)
    except TimeoutError:
        timer.mark_last("timeout")
        logger.warning("Background init timed out after 180s")
        app_dependencies.startup_error = "Background init timed out"
    except Exception as e:
        logger.warning(f"Background init failed: {e}")
        app_dependencies.startup_error = str(e)

    # YIELD NOW — Railway health check can reach /api/health
    timer.log(logger, healthcheck_timeout_s=330)
    # NEW-OPS-8 / NEW-LOAD-4 / NEW-LOAD-5: one budget table and one capacity line.
    log_runtime_budget(logger, settings)
    # T-E2: say the spend-cap state at boot, so a refusal is never a mystery.
    await log_budget_headroom(logger, settings)
    # X41: the governed chat evidence harness can refuse every turn by having no store
    # adapter, and the retrieval node returns its result directly (no fall-through to the
    # legacy lane), so say which adapters it actually has before the first question.
    try:
        from services.evidence_harness_diagnostics import log_evidence_harness_state

        log_evidence_harness_state(logger, settings)
    # Callees only import and read settings; a wider error is a real bug, so it propagates.
    except (ImportError, AttributeError) as harness_boot_exc:  # a status line never fails boot
        logger.warning("Evidence harness state unavailable at boot: %s", harness_boot_exc)
    # X41: the in-ingest speaker gate can refuse to verify. Say whether it is armed, in
    # its own units, before the first ingest asks it for a verdict.
    try:
        from services import speaker_gate

        speaker_gate.log_status(logger, settings)
    except Exception as gate_boot_exc:  # boot must never fail on a status line
        logger.warning("Speaker gate status unavailable at boot: %s", gate_boot_exc)
    try:
        from services.editorial.artifact_store import log_status as log_artifact_store

        log_artifact_store(logger, settings)
    # Callees only import and read settings; a wider error is a real bug, so it propagates.
    except (ImportError, AttributeError) as artifact_boot_exc:  # a status line never fails boot
        logger.warning("Editorial artifact store status unavailable at boot: %s", artifact_boot_exc)
    logger.info("=== Server accepting requests ===")
    warm_task = None
    if settings.warm_cache_on_start:
        from scripts.warm_cache import run_in_process

        warm_task = asyncio.create_task(run_in_process(), name="warm_cache")
    restore_mirror_sweeper = None
    from app import dependencies as _health_flags

    try:
        from services.personalization.restore_fence import RestoreMirrorSweeper

        restore_mirror_sweeper = RestoreMirrorSweeper(
            client_getter=lambda: getattr(container, "supabase_client", None),
            redis_url_getter=lambda: getattr(settings, "redis_url", None),
        )
        restore_mirror_sweeper.start()
        app.state.restore_mirror_sweeper = restore_mirror_sweeper
        logger.info("Lifespan: restore mirror sweeper started")
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, AttributeError) as exc:
        # Not fatal (the fence itself still fails closed), but surfaced: the flag
        # makes /api/health report restore_mirror_sweeper as degraded.
        _health_flags.restore_mirror_sweeper_error = type(exc).__name__
        logger.error("Lifespan: restore mirror sweeper failed to start (%s)", type(exc).__name__)
    yield
    if warm_task is not None and not warm_task.done():
        warm_task.cancel()
    if restore_mirror_sweeper is not None:
        try:
            await restore_mirror_sweeper.stop()
        except (RuntimeError, OSError) as exc:
            logger.warning("Restore mirror sweeper shutdown error: %s", type(exc).__name__)

    logger.info("Shutting down — waiting for in-flight requests (R3 graceful drain)...")
    drain_waited = 0.0
    while _INFLIGHT > 0 and drain_waited < _DRAIN_TIMEOUT_S:
        await asyncio.sleep(0.25)
        drain_waited += 0.25
    if _INFLIGHT > 0:
        logger.warning(
            f"Graceful drain timeout after {_DRAIN_TIMEOUT_S}s — {_INFLIGHT} request(s) still active"
        )
    else:
        logger.info(f"Graceful drain complete in {drain_waited:.1f}s")

    try:
        scheduler_shutdown = getattr(app.state, "scheduler_shutdown", None) or shutdown_scheduler
        if callable(scheduler_shutdown):
            scheduler_shutdown()
    except Exception as e:
        logger.warning(f"Scheduler shutdown error: {e}")

    telemetry_worker.stop()

    try:
        from services.config_watcher import stop_config_watcher

        await stop_config_watcher()
    except Exception as e:
        logger.warning(f"Config watcher shutdown error: {e}")

    if getattr(container, "job_queue", None) and getattr(container.job_queue, "_running", False):
        try:
            await container.job_queue.stop()
            logger.info("JobQueue workers stopped")
        except Exception as e:
            logger.warning(f"JobQueue shutdown error: {e}")

    if getattr(container, "llm_queue", None):
        try:
            await container.llm_queue.stop()
            logger.info("LLMQueue stopped")
        except Exception as e:
            logger.warning(f"LLMQueue shutdown error: {e}")

    if getattr(container, "request_queue", None):
        try:
            await container.request_queue.stop()
            logger.info("RequestQueue stopped")
        except Exception as e:
            logger.warning(f"RequestQueue shutdown error: {e}")

    try:
        lightrag = getattr(container, "lightrag", None)
        rag = getattr(lightrag, "rag", None)
        finalize_storages = getattr(rag, "finalize_storages", None)
        if callable(finalize_storages):
            await finalize_storages()
            logger.info("Lifespan: LightRAG storages finalized")
    except Exception as exc:
        logger.warning("LightRAG shutdown cleanup error: %s", exc)
    try:
        memory_service = getattr(container, "memory_service", None)
        close_memory = getattr(memory_service, "close", None)
        if callable(close_memory):
            await close_memory()
            logger.info("Lifespan: MemoryServiceV2 closed")
    except Exception as exc:
        logger.warning("MemoryServiceV2 shutdown cleanup error: %s", exc)

    await async_shutdown()


# === App Creation ===

# Gate Swagger docs in production to avoid exposing the full API schema.
_docs_url = "/docs" if (not settings.is_production or settings.show_swagger) else None
_redoc_url = "/redoc" if (not settings.is_production or settings.show_swagger) else None
_openapi_url = "/openapi.json" if (not settings.is_production or settings.show_swagger) else None

app = FastAPI(
    title="Mukthi Guru API",
    description="AI Spiritual Guide — Sri Preethaji & Sri Krishnaji's teachings",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=_docs_url,
    redoc_url=_redoc_url,
    openapi_url=_openapi_url,
)

# Trusted Host — validate Host header (only in production)
if settings.is_production:
    _allowed = [h.strip() for h in settings.allowed_hosts.split(",") if h.strip()]
    # Railway health checker uses *.railway.app hostnames — always allow them
    _allowed.extend(["localhost", "127.0.0.1", ".railway.app", "healthcheck.railway.app"])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed)

# CORS — allow frontend origins (enforcing explicit allowlist and secure headers in production)
cors_origins = settings.cors_origins_list


def _build_origin_regex(origins: list[str]) -> str | None:
    """Build a regex for wildcard origins, leaving all other metacharacters literal."""
    wildcard_patterns = []
    for origin in origins:
        if "*" not in origin:
            continue
        escaped = re.escape(origin)
        # re.escape turns '*' into '\*'; replace the escaped wildcard with a
        # subdomain-segment matcher so '*.example.com' matches 'app.example.com'.
        pattern = escaped.replace(r"\*", r"[^/]+")
        wildcard_patterns.append(pattern)
    return "|".join(wildcard_patterns) if wildcard_patterns else None


def _assert_no_bare_wildcard_origin(origins: list[str]) -> None:
    """SEC-008: a bare "*" would become a credentialed match-anything regex."""
    if any(o.strip() == "*" for o in origins):
        raise RuntimeError(
            "CORS_ORIGINS contains a bare '*' wildcard, which is refused in production "
            "(it would be served as a credentialed match-anything origin). "
            "List explicit origins or scoped patterns such as 'https://*.example.com'."
        )


if settings.is_production:
    _assert_no_bare_wildcard_origin(cors_origins)
    # In production, strictly enforce explicit origins (no wildcard origins with credentials)
    cors_origins_exact = [o for o in cors_origins if o != "*" and "*" not in o]
    cors_origins_regex = _build_origin_regex(cors_origins)
    if len(cors_origins_exact) < len(cors_origins):
        removed = [o for o in cors_origins if o == "*" or "*" in o]
        logger.info(
            "CORS wildcard origins converted to regex patterns in production: %s "
            "(served via CORSMiddleware allow_origin_regex — not dropped)",
            removed,
        )
    if not cors_origins_exact:
        logger.warning(
            "CORS exact-origins allowlist is empty in production; requests from browsers may be blocked.",
        )
    cors_allow_headers = [
        "Authorization",
        "Content-Type",
        "X-Session-Id",
        "X-Correlation-Id",
        "X-Organization-ID",
        "Idempotency-Key",
        # Sent by the SPA (src/lib/secondBrainApi.ts, src/admin/lib/api.ts). A header
        # missing here fails the browser preflight, which the UI reports as "failed (—)".
        "X-Brain-Unlock",
        "X-CSRF-Token",
    ]
else:
    cors_origins_exact = [o for o in cors_origins if "*" not in o]
    cors_origins_regex = _build_origin_regex(cors_origins)
    cors_allow_headers = [
        "Authorization",
        "Content-Type",
        "X-Session-Id",
        "X-Correlation-Id",
        "X-Organization-ID",
        "Idempotency-Key",
        "X-Test-Key",
        "X-Brain-Unlock",
        "X-CSRF-Token",
    ]

# RP-A4 (2026-10-13): one boot line stating the effective serving posture, so
# the deploy log — not tribal knowledge — proves which gate and policy served.
# Review 2026-10-14: bridge_enabled + route_enabled distinguish live
# first-person serving from the pre-bridge path on the same line.
logger.info(
    "Serving posture: first_person(route=%s bridge=%s collection=%s fallback=%s weak_match=%s min_score=%s model=%s)",
    getattr(settings, "first_person_route_enabled", "?"),
    getattr(settings, "first_person_chat_bridge_enabled", "?"),
    getattr(settings, "first_person_collection", "?"),
    getattr(settings, "first_person_llm_fallback_enabled", "?"),
    getattr(settings, "first_person_serve_weak_match", "?"),
    getattr(settings, "first_person_relevance_min_score", "?"),
    getattr(settings, "first_person_relevance_model", "") or "<provider-default>",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins_exact,
    allow_origin_regex=cors_origins_regex or None,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=cors_allow_headers,
)


# Correlation ID middleware — generates UUID per request
class CorrelationIDMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers", [])
        raw_cid = None
        for k, v in headers:
            kl = k.lower()
            if kl == b"x-correlation-id":
                raw_cid = v.decode("utf-8", errors="replace")
                break
            if kl == b"x-request-id" and raw_cid is None:
                raw_cid = v.decode("utf-8", errors="replace")

        from app.security_utils import validate_correlation_id

        cid = validate_correlation_id(raw_cid) if raw_cid else None
        if not cid:
            cid = str(uuid.uuid4())[:8]

        cid_token = correlation_id_var.set(cid)
        from app.context import request_id_var as _req_id_var

        req_token = set_request_id(cid)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                msg_headers = list(message.get("headers", []))
                msg_headers.append((b"x-correlation-id", cid.encode("utf-8")))
                message["headers"] = msg_headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            correlation_id_var.reset(cid_token)
            _req_id_var.reset(req_token)


if settings.enable_correlation_ids:
    app.add_middleware(CorrelationIDMiddleware)

# ── Security Headers Middleware (auto-added by security_audit.py) ──
# CSP is generated per-request with a fresh nonce so 'unsafe-inline' is not needed.
_SECURITY_HEADERS_STATIC = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(self), geolocation=()",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-XSS-Protection": "1; mode=block",
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Pragma": "no-cache",
}


class SecurityHeadersMiddleware:
    """Adds OWASP-recommended security headers to every response.
    Generates a per-request nonce for the Content-Security-Policy."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        nonce = secrets.token_urlsafe(16)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                msg_headers = list(message.get("headers", []))
                existing_names = {k.lower() for k, _ in msg_headers}
                for name, value in _SECURITY_HEADERS_STATIC.items():
                    encoded_name = name.lower().encode("ascii")
                    if encoded_name not in existing_names:
                        msg_headers.append((encoded_name, value.encode("utf-8")))
                csp = build_csp(nonce)
                msg_headers.append((b"content-security-policy", csp.encode("utf-8")))
                message["headers"] = msg_headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(SecurityHeadersMiddleware)

# ── Distributed rate limiters (Redis-backed sliding window) ──
# Falls back to process-local TTLRateLimiter automatically if Redis is unavailable.
# Replaces former ExponentialBackoffRateLimiter + TTLRateLimiter (process-local, audit P0-6).
_redis_url_for_rl = (
    settings.redis_url
    if (settings.redis_url and settings.redis_url.startswith(("redis://", "rediss://", "unix://")))
    else None
)

try:
    _admin_rl_parts = settings.admin_rate_limit.split("/")
    _admin_rl_max = int(_admin_rl_parts[0]) if _admin_rl_parts else 60
except (ValueError, IndexError):
    _admin_rl_max = 60

# Explicit union: no shared base class across the three limiter
# implementations, so mypy otherwise infers the narrower type of whichever
# branch assigns first and flags the other branch as incompatible.
_AUTH_RATE_LIMITER: RedisBackedRateLimiter | ExponentialBackoffRateLimiter
_ADMIN_RATE_LIMITER: RedisBackedRateLimiter | TTLRateLimiter

if _redis_url_for_rl:
    _AUTH_RATE_LIMITER = RedisBackedRateLimiter(
        redis_url=_redis_url_for_rl,
        ttl=60.0,
        max_requests=5,
        backoff_base=settings.auth_backoff_base_seconds,
        backoff_multiplier=settings.auth_backoff_multiplier,
    )
    _ADMIN_RATE_LIMITER = RedisBackedRateLimiter(
        redis_url=_redis_url_for_rl,
        ttl=60.0,
        max_requests=_admin_rl_max,
    )
    logger.info("Auth/Admin rate limiters: Redis-backed distributed sliding window")
else:
    # No Redis configured — fall back to process-local limiters (acceptable for single-worker dev)
    _AUTH_RATE_LIMITER = ExponentialBackoffRateLimiter(
        ttl=60.0,
        max_requests=5,
        backoff_base=settings.auth_backoff_base_seconds,
        backoff_multiplier=settings.auth_backoff_multiplier,
    )
    _ADMIN_RATE_LIMITER = TTLRateLimiter(ttl=60.0, max_requests=_admin_rl_max)
    logger.warning(
        "Auth/Admin rate limiters: process-local (Redis not configured) — not safe for multi-worker deploy"
    )


# Auth endpoint rate limiter middleware — tight limits on login/reset/register
# /api/auth/anon-session included (F-COST-1): unthrottled anon-session minting
# lets one IP mint ~200 sessions/min x anon_quota_messages free LLM turns/min.
_AUTH_LIMIT_PATHS: frozenset[str] = frozenset(
    {
        "/api/auth/jwt/login",
        "/api/auth/register",
        "/api/auth/forgot-password",
        "/api/auth/reset-password",
        "/api/auth/anon-session",
    }
)


class AuthRateLimitMiddleware:
    """Rate-limit auth POSTs as pure ASGI middleware.

    The earlier ``@app.middleware("http")`` version (BaseHTTPMiddleware) read the
    JSON body with ``await request.json()``. Each body read nests Starlette's
    ``receive`` wrappers; under load that recursion overflowed the C stack and
    segfaulted the whole backend (2026-11-12: reproduced with 300 POSTs to
    /api/auth/anon-session, and the crash killed graded-4/-5/-6 captures). This
    version buffers the body once and replays it to the handler.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in _AUTH_LIMIT_PATHS
        ):
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        client = scope.get("client")
        client_ip = client[0] if client else "unknown"
        ip_key = f"auth_rl:ip:{path}:{client_ip}"

        ip_allowed, ip_retry_after = await _AUTH_RATE_LIMITER.is_allowed_async(ip_key)
        if not ip_allowed:
            response = JSONResponse(
                status_code=429,
                content={
                    "error": "Too Many Requests",
                    "message": "Auth rate limit exceeded. Try again later.",
                },
                headers={"Retry-After": str(int(ip_retry_after))},
            )
            await response(scope, receive, send)
            return

        body, disconnected = await _buffer_request_body(receive)
        acct_key = None
        try:
            parsed = json.loads(body) if body else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed = None
        email = ""
        if isinstance(parsed, dict):
            email = parsed.get("email") or parsed.get("username") or ""
        if email:
            acct_key = f"auth_rl:acct:{email}"
            acct_allowed, acct_retry_after = await _AUTH_RATE_LIMITER.is_allowed_async(acct_key)
            if not acct_allowed:
                await _AUTH_RATE_LIMITER.record_attempt_async(ip_key, success=False)
                response = JSONResponse(
                    status_code=429,
                    content={
                        "error": "Too Many Requests",
                        "message": "Too many login attempts for this account. Try again later.",
                    },
                    headers={"Retry-After": str(int(acct_retry_after))},
                )
                await response(scope, receive, send)
                return

        status_holder: dict[str, int] = {}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
            await send(message)

        await self.app(scope, _replay_receive(body, disconnected, receive), send_wrapper)

        success = status_holder.get("status", 500) < 400
        await _AUTH_RATE_LIMITER.record_attempt_async(ip_key, success=success)
        if acct_key is not None:
            await _AUTH_RATE_LIMITER.record_attempt_async(acct_key, success=success)


async def _buffer_request_body(receive) -> tuple[bytes, bool]:
    """Read the whole request body once. Returns (body, client_disconnected)."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return b"".join(chunks), True
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            return b"".join(chunks), False


def _replay_receive(body: bytes, disconnected: bool, receive):
    """Hand the buffered body to the handler, then defer to the real channel."""
    delivered = False

    async def replay():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        if disconnected:
            return {"type": "http.disconnect"}
        return await receive()

    return replay


app.add_middleware(AuthRateLimitMiddleware)


# Admin endpoint rate limiter — tighter limits to prevent admin API abuse
_ADMIN_LIMIT_PATH = "/api/admin/"


@app.middleware("http")
async def admin_rate_limit_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if request.url.path.startswith(_ADMIN_LIMIT_PATH):
        client_ip = request.client.host if request.client else "unknown"
        key = f"admin_rl:{client_ip}"
        result = await _ADMIN_RATE_LIMITER.is_allowed_async(key)
        # RedisBackedRateLimiter returns (allowed, retry_after); TTLRateLimiter returns bool.
        allowed = result[0] if isinstance(result, tuple) else result
        retry_after = result[1] if isinstance(result, tuple) else 60
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={
                    "error": "Too Many Requests",
                    "message": "Admin rate limit exceeded. Try again later.",
                },
                headers={"Retry-After": str(int(retry_after))},
            )
    return await call_next(request)


# Token-bucket rate limiter for /api/chat (only when Redis is configured)
from app.middleware.rate_limit import TokenBucketMiddleware

if settings.redis_url and settings.redis_url.startswith(("redis://", "rediss://", "unix://")):
    app.add_middleware(
        TokenBucketMiddleware,
        redis_url=settings.redis_url,
        capacity=settings.chat_token_bucket_capacity,
        refill_per_sec=settings.chat_token_bucket_refill_per_minute / 60,
    )

# Audit logging middleware — logs method, path, status, duration for all requests
from app.middleware.audit import AuditLogMiddleware

app.add_middleware(AuditLogMiddleware)

# Idempotency middleware for mutating endpoints (Phase 3.3)
from app.middleware.idempotency import IdempotencyMiddleware

if settings.redis_url and settings.redis_url.startswith(("redis://", "rediss://", "unix://")):
    app.add_middleware(IdempotencyMiddleware, redis_url=settings.redis_url)

# ProxyHeadersMiddleware — resolve real client IP behind reverse proxies (Nginx/Railway)
# Trust X-Forwarded-For only from the configured proxy ranges (FORWARDED_ALLOW_IPS, e.g.
# 10.0.0.0/8 on Railway). A wildcard let any client spoof its IP and dodge per-IP limits;
# production already refuses "*" (Settings validator). Unset = loopback only, uvicorn's default.
app.add_middleware(
    ProxyHeadersMiddleware,
    trusted_hosts=[h.strip() for h in settings.forwarded_allow_ips.split(",") if h.strip()]
    or ["127.0.0.1"],
)

# Every 429 on the chat surface carries the verified helplines (the limiter runs
# before any crisis check). Adds one field; classifies and exempts nothing.
from app.middleware.crisis_support_on_refusal import CrisisSupportOnRefusalMiddleware  # noqa: E402

app.add_middleware(CrisisSupportOnRefusalMiddleware)


# In-flight tracker middleware for graceful drain (R3)
@app.middleware("http")
async def inflight_tracker(request: Request, call_next):
    """Increment/decrement global in-flight counter for graceful shutdown drain."""
    global _INFLIGHT
    _INFLIGHT += 1
    try:
        return await call_next(request)
    finally:
        _INFLIGHT -= 1


# ── Global request-level timeout middleware ──
# Caps every HTTP request at middleware_timeout (default pipeline_timeout + 15).
# E1: separate setting so the pipeline's own deadline (graceful fallback)
# always fires before the middleware 504s. Streaming (SSE) paths are excluded
# — they intentionally hold the connection open.
_STREAMING_PATHS: frozenset[str] = frozenset({"/api/chat/stream"})


@app.middleware("http")
async def request_timeout_middleware(request: Request, call_next):
    """Global request timeout — belt-and-suspenders safety net for all routes."""
    if request.url.path in _STREAMING_PATHS:
        return await call_next(request)
    timeout_val: float = float(
        getattr(
            settings, "middleware_timeout", float(getattr(settings, "pipeline_timeout", 180)) + 15
        )
    )
    try:
        return await asyncio.wait_for(call_next(request), timeout=timeout_val)
    except TimeoutError:
        logger.error(
            f"Global request timeout ({timeout_val:.0f}s) on {request.method} {request.url.path}"
        )
        REQUEST_COUNT.labels(status="timeout").inc()
        return JSONResponse(
            status_code=504,
            content={
                "error": "Gateway Timeout",
                "message": "The request took too long to process. Please try again.",
            },
        )


# SlowAPI limiter wiring
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    _rate_limit_exceeded_handler,  # type: ignore[arg-type]  # slowapi's own handler is
    # typed for RateLimitExceeded specifically; Starlette's signature wants the
    # generic Exception. Standard, documented slowapi usage -- not a bug.
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Global error boundary catching all unhandled exceptions (PROD-OPS-04)."""
    error_id = f"err_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    correlation_id = (
        getattr(request.state, "correlation_id", None)
        or request.headers.get("x-correlation-id")
        or request.headers.get("x-request-id")
        or ""
    )
    request_id = (
        getattr(request.state, "request_id", None) or request.headers.get("x-request-id") or ""
    )
    user_id = getattr(request.state, "user_id", None) or ""
    logger.error(
        f"Unhandled server error on {request.url.path} (error_id: {error_id}, correlation_id: {correlation_id}): {exc}",
        exc_info=True,
        extra={
            "error_id": error_id,
            "correlation_id": correlation_id,
            "request_id": request_id,
            "path": request.url.path,
            "user_id": user_id,
        },
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": "An internal error occurred",
            "message": "We encountered an issue processing your request. Please try again.",
            "error_id": error_id,
            "correlation_id": correlation_id,
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    safe_errors = []
    for err in exc.errors():
        safe_err = {k: v for k, v in err.items() if k != "input"}
        safe_errors.append(safe_err)
    logger.warning(f"Validation error on {request.url.path}: {safe_errors}")
    return JSONResponse(
        status_code=422,
        content={"error": "Validation failed", "message": "Invalid request data."},
    )


# === Routers ===

app.include_router(auth_router, prefix="/api/auth")
app.include_router(admin_router, prefix="/api/admin")
app.include_router(admin_video_review_router, prefix="/api/admin/fp-videos")
app.include_router(feedback_router, prefix="/api")
app.include_router(health_router, prefix="")
app.include_router(capabilities_router, prefix="/api")
app.include_router(cache_metrics_router, prefix="/api")
app.include_router(chat_router, prefix="/api")
app.include_router(assistants_router, prefix="/api")
app.include_router(ingest_router, prefix="/api")
app.include_router(speech_router, prefix="/api")
app.include_router(profile_router, prefix="/api")
app.include_router(memory_router, prefix="/api")
app.include_router(teachings_router, prefix="/api")
app.include_router(support_router, prefix="/api")
app.include_router(waitlist_router, prefix="/api")
app.include_router(notebooks_router, prefix="/api")
app.include_router(srs_router, prefix="/api")
app.include_router(push_router, prefix="/api")
app.include_router(cancel_flow_router, prefix="/api")
app.include_router(compliance_router)
app.include_router(retention_router)
app.include_router(learning_paths_router)
app.include_router(organizations_router)
app.include_router(ritual_router)
app.include_router(metrics_router)
app.include_router(healing_course_router)
from app.api.kg import router as kg_router

app.include_router(kg_router, prefix="/api")

from app.api.second_brain import router as second_brain_router

app.include_router(second_brain_router, prefix="/api")

from app.api.job_routes import router as job_router

app.include_router(job_router)

from app.api.canonical_memory import router as canonical_memory_router

app.include_router(canonical_memory_router, prefix="/api")

# Mount trace dashboard routes
from app.trace_dashboard import router as trace_router

app.include_router(trace_router)

from app.api.search_routes import router as search_router

app.include_router(search_router)

from app.api.editorial import router as editorial_router
from app.api.first_person import router as first_person_router

# Owner-only, file-backed first-person review candidate preview. The route
# itself refuses to run unless FIRST_PERSON_LOCAL_REVIEW_ENABLED=true and
# IS_PRODUCTION is false, so including it here exposes nothing by default.
from app.api.first_person_local_review import router as first_person_local_review_router
from app.api.governance_archive import router as governance_archive_router

app.include_router(first_person_router, prefix="/api")
app.include_router(first_person_local_review_router, prefix="/api")
app.include_router(editorial_router)
app.include_router(governance_archive_router)
app.include_router(whatsapp_router, prefix="/api/whatsapp")


@app.get("/.well-known/jwks.json", tags=["auth"])
async def get_jwks():
    from services.auth_service import get_jwks_dict

    return get_jwks_dict()


# === Mount Gradio UI (gated; disabled by default in production) ===
if os.getenv("ENABLE_GRADIO_UI", "false").lower() in ("1", "true", "yes"):
    try:
        import gradio as gr

        from app.gradio_ui import create_demo

        _gradio_user = os.getenv("GRADIO_USER")
        _gradio_pass = os.getenv("GRADIO_PASS")
        _auth = (_gradio_user, _gradio_pass) if _gradio_user and _gradio_pass else None
        if _auth is None:
            logger.warning(
                "Gradio UI enabled without GRADIO_USER/GRADIO_PASS — refusing to mount unauthenticated UI."
            )
        else:
            gr.mount_gradio_app(app, create_demo(), path="/ui", auth=_auth)
            logger.info("✅ Gradio Chat UI mounted at /ui (basic auth enabled)")
    except Exception as e:
        logger.warning(f"Failed to mount Gradio UI: {e}")
else:
    logger.info("Gradio UI disabled (set ENABLE_GRADIO_UI=true to enable)")


@app.get("/")
async def root():
    return {"status": "ok", "service": "askmukthiguru-backend"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=True,
    )
