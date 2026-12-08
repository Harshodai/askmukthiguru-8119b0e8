import logging
import os
import sys
import warnings
from pathlib import Path

# Suppress all warnings ruthlessly during testing — must be set BEFORE any
# third-party imports to catch import-time warnings.
warnings.filterwarnings("ignore")

# The LangChainPendingDeprecationWarning (langchain_core bug) has a mismatch
# between its instance class and the category argument passed to warnings.warn,
# so filterwarnings("ignore") doesn't suppress it. Catch it with a static filter
# before any third-party import triggers it.
_orig_warn_fn = warnings.warn


def _suppress_langchain_warn(*args, **kwargs):
    if args and "allowed_objects" in str(args[0]):
        return
    return _orig_warn_fn(*args, **kwargs)


warnings.warn = _suppress_langchain_warn

# Unit/full tests must not emit spans to an external collector by default.
# Observability integration tests explicitly opt in with monkeypatch; this keeps
# ordinary test runs deterministic when Jaeger/OTLP is not running.
os.environ.setdefault("OTEL_ENABLED", "false")

if not os.environ.get("OPENROUTER_API_KEY"):
    os.environ["OPENROUTER_API_KEY"] = "dummy-openrouter-test-key"

# app/main.py caps the process with RLIMIT_DATA (default 6144 MB) at import.
# RLIMIT_DATA counts VIRTUAL private mappings (thread stacks, glibc malloc
# arenas, model mmaps), and a pytest process that imports torch/onnx/numpy and
# runs ~9.5k tests grows virtual size ~3x its RSS. On a CI runner that tripped
# the ceiling: "can't start new thread", MemoryError, then exit 134 (see
# lessons.md L-CI-RLIMIT-1). Production already disables it (docker-compose
# sets 0); the runner's cgroup is the real guard. Must be set BEFORE
# `app.main` is imported anywhere below.
os.environ.setdefault("PYTHON_MEMORY_LIMIT_MB", "0")

# Add backend/ to sys.path first so that 'app' and 'services' imports resolve
# regardless of whether pytest is invoked from the repo root or backend/.
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _BACKEND_DIR)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TESTS_DIR)

from redis_url_safety import COMPOSE_REDIS_HOSTS, force_test_database, validate_test_redis_url

# Configure threading limits before heavy numerical libraries are imported.
from app.core.threading_config import configure_threading

configure_threading()

# Redis logical database reserved for the test suite. The application uses /0;
# keeping the suite off it means the per-test flush below can never destroy a
# developer's running state.
_TEST_REDIS_DB = 15
# Remote Redis is never inferred from .env.test. CI must opt in from its process
# environment when its dedicated test service is not a local/Compose endpoint.
_ALLOW_REMOTE_TEST_REDIS = os.environ.get("ALLOW_REMOTE_TEST_REDIS_DB15") == "true"


def _resolve_test_redis_url() -> str:
    """Pick a Redis URL the test process can actually reach, always on DB /15.

    An exported REDIS_URL always wins (CI, docker-compose runs) BUT its DB
    component is ALWAYS rewritten to /_TEST_REDIS_DB (15) so the test suite
    never touches the running application's Redis DB (/0). In Docker, the
    compose env sets REDIS_URL pointing at /0; without this rewrite the
    per-test flush() could wipe the backend's live state.

    Otherwise fall back to the gitignored ``backend/.env`` — rewriting its
    host, because that file is written for the compose network (``redis:6379``)
    and that name does not resolve on a developer's host, while the credentials
    do apply to the published localhost port.

    Why this exists: the previous passwordless ``redis://localhost:6379/0``
    default could not authenticate against a password-protected Redis, causing
    11 tests to fail with ``AuthenticationError`` / ``LLMBudgetUnavailable``.

    Still never commits a password: the value is read at runtime from a file
    that is gitignored, and the last resort remains passwordless localhost.
    """
    explicit = os.environ.get("REDIS_URL")
    if explicit:
        try:
            from urllib.parse import urlsplit

            hostname = (urlsplit(explicit).hostname or "").casefold()
            host_override = (
                "127.0.0.1"
                if not os.path.exists("/.dockerenv") and hostname in COMPOSE_REDIS_HOSTS
                else None
            )
            return force_test_database(
                explicit, database=_TEST_REDIS_DB, host_override=host_override
            )
        except Exception:
            # Leave malformed values intact; the validation below fails closed.
            return explicit
        return explicit

    env_file = os.path.join(_BACKEND_DIR, ".env")
    try:
        with open(env_file, encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line.startswith("REDIS_URL="):
                    continue
                candidate = line.split("=", 1)[1].strip().strip("'\"")
                if not candidate:
                    break
                from urllib.parse import urlsplit

                parts = urlsplit(candidate)
                if not parts.hostname:
                    break
                return force_test_database(
                    candidate,
                    database=_TEST_REDIS_DB,
                    host_override="127.0.0.1",
                )
    except OSError:
        pass

    return f"redis://localhost:6379/{_TEST_REDIS_DB}"


def _validate_test_redis_url(redis_url: str) -> str:
    """Fail closed unless Redis flushes target the reserved, safe test DB."""
    return validate_test_redis_url(
        redis_url,
        database=_TEST_REDIS_DB,
        allow_remote=_ALLOW_REMOTE_TEST_REDIS,
    )


# Point REDIS_URL to local host-mapped Redis for testing. Env-driven, with the
# gitignored .env as a fallback source of credentials — never commit a Redis
# password.
os.environ["REDIS_URL"] = _resolve_test_redis_url()
# Unit tests exercise limiter behaviour separately; collection must not require
# a Redis client merely because integration services use REDIS_URL.
os.environ["RATE_LIMIT_STORAGE_URI"] = "memory://"
# Host-run tests use the mapped localhost port; Docker tests re-apply the
# Compose service hostname after `.env.test` is loaded below.
os.environ["IS_PRODUCTION"] = "false"

# Enable the X-Test-Key benchmark auth backdoor (dev-only; guarded by
# IS_PRODUCTION=false above). Set before any app.config import so
# services.auth_service registers TestAuthStrategy at import time.
os.environ["ENABLE_TEST_AUTH"] = "true"
# Non-production fixture value — only active under IS_PRODUCTION=false +
# ENABLE_TEST_AUTH=true. Override via BENCHMARK_SECRET env var in CI.
os.environ["BENCHMARK_SECRET"] = os.environ.get(
    "BENCHMARK_SECRET", "test-benchmark-secret-for-aal2-tests"
)  # gitleaks:allow


# Ensure JWT_SECRET is set for import-time validation
os.environ["JWT_SECRET"] = os.environ.get("JWT_SECRET", "mock_jwt_secret_for_testing_12345")
os.environ["SARVAM_API_KEY"] = os.environ.get("SARVAM_API_KEY", "mock_sarvam_key_for_testing")

from dotenv import load_dotenv

# Force loading .env.test for all tests
test_env_path = os.path.join(_BACKEND_DIR, ".env.test")
if os.path.exists(test_env_path):
    load_dotenv(test_env_path, override=True)

# `.env.test` is untrusted with respect to shared state: it may contain a stale
# /0 URL or a Compose-only hostname. Re-resolve and validate AFTER dotenv loading,
# before the autouse fixture is allowed to flush anything.
os.environ["REDIS_URL"] = _validate_test_redis_url(_resolve_test_redis_url())
os.environ["RATE_LIMIT_STORAGE_URI"] = "memory://"

# `.env.test` may contain host defaults. Use the reachable Compose hostname
# inside Docker and the host-mapped port for host-run pytest.
os.environ["QDRANT_URL"] = (
    "http://qdrant:6333" if os.path.exists("/.dockerenv") else "http://127.0.0.1:6333"
)

# backend/.env sets SUPABASE_URL=http://host.docker.internal:54321 for the
# Compose network; that name does not resolve on a host-run pytest process
# (macOS/Linux dev machine), so every request 500s with
# "[Errno 8] nodename nor servname provided". Local Supabase Kong is reachable
# at localhost:54321 on the host. pydantic-settings reads .env itself (it
# doesn't populate os.environ), so an explicit os.environ["SUPABASE_URL"] is
# the only way to override it here — mirrors the REDIS_URL resolution above.
# An already-exported SUPABASE_URL (CI, staging) always wins.
if not os.path.exists("/.dockerenv") and not os.environ.get("SUPABASE_URL"):
    _env_supabase_url = None
    try:
        with open(os.path.join(_BACKEND_DIR, ".env"), encoding="utf-8") as _handle:
            for _raw in _handle:
                _line = _raw.strip()
                if _line.startswith("SUPABASE_URL="):
                    _env_supabase_url = _line.split("=", 1)[1].strip().strip("'\"")
                    break
    except OSError:
        pass
    if _env_supabase_url and "host.docker.internal" in _env_supabase_url:
        os.environ["SUPABASE_URL"] = _env_supabase_url.replace("host.docker.internal", "localhost")

# Disable rate limiting during tests to avoid Redis connections
from app.core.limiter import limiter

limiter.enabled = False

# app/api/chat.py's routes all Depends() on get_container_async, not
# get_container (L-DOCKER-18: sync Depends callables exhaust the AnyIO
# threadpool under load — see backend/CLAUDE.md). Several test modules
# (test_chat_endpoint.py, test_edge_cases.py, test_title_endpoint.py,
# test_input_truncation.py) predate that migration and only ever set
# `app.dependency_overrides[get_container] = ...`, so their mocked
# container never reached chat endpoints — the real dependency fell through
# to the live ServiceContainer (real Redis job queue), producing a live 202
# job-queue response instead of the test's mocked synchronous one. Mirror
# every override of one onto the other, once, here, instead of patching each
# of the ~40 call sites across those files.
from app.dependencies import get_container, get_container_async
from app.main import app as _app_for_overrides


class _MirroringOverrides(dict):
    """dict subclass: assigning get_container also assigns get_container_async
    (and vice versa) so a test only needs to override one to cover both.
    Also mirrors removal (__delitem__/pop) — a test that does
    `dependency_overrides.pop(get_container, None)` without this would leave
    get_container_async's mirrored entry stuck forever, since the outer
    _clear_dependency_overrides fixture only protects a test that never
    touches the dict outside its own setup/teardown; any test that pops mid-body
    and expects the pop to fully clear both keeps a stale get_container_async
    override for its own remaining assertions."""

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if key is get_container:
            super().__setitem__(get_container_async, value)
        elif key is get_container_async:
            super().__setitem__(get_container, value)

    def __delitem__(self, key):
        super().__delitem__(key)
        paired = (
            get_container_async
            if key is get_container
            else (get_container if key is get_container_async else None)
        )
        if paired is not None and paired in self:
            super().__delitem__(paired)

    def pop(self, key, *default):
        result = super().pop(key, *default)
        paired = (
            get_container_async
            if key is get_container
            else (get_container if key is get_container_async else None)
        )
        if paired is not None:
            super().pop(paired, None)
        return result


_app_for_overrides.dependency_overrides = _MirroringOverrides(
    _app_for_overrides.dependency_overrides
)

from fastapi import FastAPI as _FastAPI

_orig_fastapi_init = _FastAPI.__init__


def _fastapi_init_with_mirroring(self, *args, **kwargs):
    _orig_fastapi_init(self, *args, **kwargs)
    self.dependency_overrides = _MirroringOverrides(self.dependency_overrides)


_FastAPI.__init__ = _fastapi_init_with_mirroring

import asyncio

import pytest

logger = logging.getLogger(__name__)


@pytest.fixture
def supabase_client():
    """Provide a real Supabase client if SUPABASE_URL and SUPABASE_KEY are set.

    Skips the test with a clear message if either env var is missing,
    allowing tests to run in CI or environments without Supabase.
    """
    from app.config import settings

    supabase_url = settings.supabase_url
    supabase_key = settings.supabase_key

    if not supabase_url or not supabase_key or supabase_key == "":
        pytest.skip(
            "SUPABASE_URL or SUPABASE_KEY not set — skipping Supabase integration test. "
            "Set both in backend/.env or backend/.env.test to run."
        )

    try:
        from supabase import create_client

        client = create_client(supabase_url, supabase_key)
        # Verify connectivity with a lightweight request
        try:
            client.table("_prisma_migrations").select("*", count="exact").limit(1).execute()
        except Exception:
            pytest.skip(
                f"Supabase at {supabase_url} is not reachable — "
                "start the local Supabase stack with 'npx supabase start'"
            )
        logger.info("Supabase client initialized for %s", supabase_url)
        yield client
    except Exception as e:
        pytest.skip(f"Supabase client initialization failed: {e}")


_MANAGED_TEST_LOOP = None


def _install_managed_test_loop():
    """Replace and close only loops created by this fixture."""
    global _MANAGED_TEST_LOOP
    if _MANAGED_TEST_LOOP is not None and not _MANAGED_TEST_LOOP.is_closed():
        _MANAGED_TEST_LOOP.close()
    _MANAGED_TEST_LOOP = asyncio.new_event_loop()
    asyncio.set_event_loop(_MANAGED_TEST_LOOP)


def _ensure_current_event_loop():
    """Keep get_event_loop() usable after tests that call asyncio.run()."""
    global _MANAGED_TEST_LOOP
    try:
        current = asyncio.get_event_loop()
    except RuntimeError:
        current = None
    if current is None or current.is_closed():
        _MANAGED_TEST_LOOP = asyncio.new_event_loop()
        asyncio.set_event_loop(_MANAGED_TEST_LOOP)


@pytest.fixture(autouse=True)
def _restore_event_loop():
    # asyncio.run() closes and unsets the thread's current event loop;
    # downstream tests using get_event_loop() then raise RuntimeError. Keep a
    # current loop alive before and after each test, but close every loop that
    # this fixture created before replacing it so thousands of tests do not
    # leak selector file descriptors.
    _install_managed_test_loop()
    yield
    _close_global_redis_pool()
    _ensure_current_event_loop()


def _close_global_redis_pool():
    """Drop every module-level coalescer pool connection between tests.

    pytest-asyncio creates a fresh event loop per test, so a pooled redis
    connection created on test N's loop is dead by test N+1 and raises
    'Event loop is closed' / 'attached to a different loop' on reuse.
    Coalescers are built at import time (app/main.py:77, app/orchestrator.py:33)
    and their pools outlive every test loop. Closing via RedisCoalescer.close()
    is not enough: redis-py's aclose() does not remove connections from the
    pool lists when their transport is already dead, so we clear the lists
    directly. The pool lazily creates fresh connections on the next test's
    loop.
    """
    _log = logging.getLogger(__name__)
    for module_name, attr in (("app.main", "coalescer"), ("app.orchestrator", "_coalescer")):
        try:
            module = __import__(module_name, fromlist=[attr])
        except Exception as _ie:
            _log.debug("_close_global_redis_pool: could not import %s: %s", module_name, _ie)
            continue
        redis_client = getattr(getattr(module, attr, None), "_redis", None)
        pool = getattr(redis_client, "connection_pool", None)
        if pool is None:
            continue
        for list_attr in ("_available_connections", "_in_use_connections"):
            conns = getattr(pool, list_attr, ())
            try:
                conns.clear()
            except Exception as _ce:
                _log.debug(
                    "_close_global_redis_pool: could not clear %s.%s: %s",
                    module_name,
                    list_attr,
                    _ce,
                )


@pytest.fixture(autouse=True)
def _reset_rate_limiters():
    # ponytail: app.main._ADMIN_RATE_LIMITER / _AUTH_RATE_LIMITER are module-level
    # singletons. Redis is unreachable in this test env, so RedisBackedRateLimiter
    # silently falls back to its in-process ExponentialBackoffRateLimiter (or, if
    # REDIS_URL has no redis:// scheme, app.main constructs a plain TTLRateLimiter
    # directly) — either way, request counts accumulate across every test in the
    # same pytest process with nothing to reset them, causing spurious 429s late
    # in a full-file run that never reproduce in isolation. Reset before each test.
    from app.main import _ADMIN_RATE_LIMITER, _AUTH_RATE_LIMITER

    for _limiter in (_ADMIN_RATE_LIMITER, _AUTH_RATE_LIMITER):
        if hasattr(_limiter, "reset_fallback"):
            _limiter.reset_fallback()
        elif hasattr(_limiter, "reset"):
            _limiter.reset()

    # OpenRouterService's RPM counter is CLASS-level (shared across every
    # instance, on purpose -- see services/openrouter_service.py's class
    # docstring), so it also accumulates across every test in the same
    # pytest process unless reset here.
    from services.openrouter_service import OpenRouterService

    OpenRouterService.reset_shared_rate_limiter()

    # app/api/kg.py keeps module-level TTLRateLimiters keyed by user id; every
    # TestClient call from "admin-1" anywhere in the process counts against the
    # same 30/min bucket, so a late /kg/subgraph assertion sees 429 in full runs.
    import app.api.kg as _kg

    for _name in ("_KG_SUBGRAPH_RATE_LIMITER", "_KG_PERSONAL_RATE_LIMITER"):
        getattr(_kg, _name)._store.clear()

    # HealthMonitor (services/health_monitor.py) is a process-wide singleton
    # doing phi-accrual failure detection per dependency. A circuit breaker's
    # can_execute() consults it (settings.phi_accrual_enabled defaults True)
    # even for a brand-new DefaultCircuitBreaker instance, so any earlier test
    # that records 3+ consecutive failures for a provider (e.g. simulating a
    # 429/503) leaves it permanently unhealthy for every later test in the
    # same process — a fresh circuit breaker opens immediately on construction
    # with no failure of its own. Reproduced: test_openrouter.py passes in
    # isolation but fails when run after test_openrouter_resilience.py in the
    # same process. Reset before each test.
    from services.health_monitor import HealthMonitor

    HealthMonitor().reset_all()
    yield


@pytest.fixture(autouse=True)
def _default_startup_complete():
    # ponytail: app.api.chat._reject_if_queue_unattended() (2026-09-13, the
    # queue-safety fix) checks app.dependencies.startup_complete and 503s
    # when it's falsy. The real value is only ever set True by main.py's
    # lifespan, which never runs in these tests, so every /api/chat(/stream)
    # test got a 503 before reaching its actual test logic (queue-full,
    # Redis-outage, etc. — a real regression, caught by running the full
    # suite). Default it True here; test_chat_readiness_guard.py's own tests
    # monkeypatch it explicitly per-case and are unaffected by this default.
    import app.dependencies as _app_deps

    original = getattr(_app_deps, "startup_complete", False)
    _app_deps.startup_complete = True
    yield
    _app_deps.startup_complete = original


@pytest.fixture(autouse=True)
def _clear_dependency_overrides():
    # ponytail: app.dependency_overrides is a dict on the single shared `app`
    # object imported by every test module; several tests (test_edge_cases.py,
    # test_chat_endpoint.py) set app.dependency_overrides[get_container] /
    # [get_current_user_from_supabase] and never clear it, so it leaks into
    # every test that runs later in the same process and shares `app` (e.g.
    # test_health.py's client = TestClient(app) — the exact failure this fixes).
    # Snapshot + restore rather than blind-clear, in case a future test wants
    # a genuinely persistent override across its own sub-tests.
    from app.main import app as _app

    saved = dict(_app.dependency_overrides)
    try:
        from services.tenant_context import TenantContext

        TenantContext.reset()
    except Exception:
        pass
    yield
    _app.dependency_overrides.clear()
    _app.dependency_overrides.update(saved)
    try:
        from services.tenant_context import TenantContext

        TenantContext.reset()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _restore_fence_open_for_route_tests(monkeypatch):
    """Open the restore serving fence for the ~70 route tests that mock the container.

    Why: the fence dependency fails closed when it cannot read Postgres, and these
    tests have no fence table. Patching the module function (not an app override)
    also covers tests that build their own FastAPI app around a router. The
    fence's real behaviour is proven in tests/test_restore_serving_fence_20261204.py,
    which restores the real function.
    """
    from services.personalization import restore_fence

    monkeypatch.setattr(restore_fence, "is_serving_allowed", lambda _client: True)
    # The external ledger mirror talks to Redis; unit tests must never reach a
    # developer's real Redis (a test run once leaked into local Qdrant). The
    # ledger functions are exercised with an explicit fake in the fence tests.
    monkeypatch.setattr(restore_fence, "record_ledger_high_water", lambda *_a, **_k: None)
    monkeypatch.setattr(
        restore_fence, "auto_fence_if_ledger_behind", lambda *_a, **_k: "no_external_ledger"
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_publication_manifest_dir(tmp_path, monkeypatch):
    """Ingest tests write a publication manifest; keep it out of the repo tree.

    A stray audits/manifests/corpus_publication_manifest_*.json left by a test run
    used to satisfy the startup publication gate on a developer machine.
    """
    from app.config import settings

    monkeypatch.setattr(
        settings, "corpus_publication_manifest_dir", str(tmp_path / "publication_manifests")
    )


@pytest.fixture(autouse=True)
def _legacy_two_slot_serving_baseline(monkeypatch):
    """The suite baseline is the legacy two-slot posture, not whatever ``.env`` says.

    On 2026-11-01 the owner moved local serving to v10-only
    (``FIRST_PERSON_COLLECTION=first_person_v10`` with
    ``FIRST_PERSON_CONTEXT_TERMINAL_ENABLED=true``). Under that posture the legacy
    store is unreachable by design, so 37 tests that exercise the legacy retrieval
    path stopped seeing their mocked store and failed — a test/environment
    coupling, not a code regression (the same trap as lessons.md L-env-driven).
    v10-only mode and every other posture are pinned explicitly by
    ``test_first_person_v10_only.py``; here the baseline is pinned so a developer's
    ``.env`` cannot change what the suite measures.

    This uses its own ``pytest.MonkeyPatch`` rather than the ``monkeypatch``
    fixture: a test that calls ``monkeypatch.undo()`` mid-test (the RP-A5
    fingerprint restore tests do) also undoes every patch made through that
    instance, fixture patches included, which silently reverted these three
    values and re-keyed the exact cache. A separate instance cannot be undone
    from a test body.
    """
    from app.config import settings

    mp = pytest.MonkeyPatch()
    mp.setattr(settings, "first_person_collection", "first_person_v8")
    mp.setattr(settings, "first_person_context_collection", "first_person_v11")
    mp.setattr(settings, "first_person_context_terminal_enabled", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _neutral_clip_length_window(monkeypatch):
    """Most first-person fixtures use one-line clips to test OTHER gates.

    The production length window (23 to 300 words, app/config.py) is pinned explicitly in
    tests/test_showability_gates_2026_10_31.py; elsewhere it is widened so a toy clip
    exercises the gate under test and not the length floor.
    """
    from app.config import settings

    monkeypatch.setattr(settings, "first_person_min_answer_words", 0)
    monkeypatch.setattr(settings, "first_person_max_answer_words", 10**6)
    monkeypatch.setattr(settings, "first_person_require_speaker_verified", False)
    monkeypatch.setattr(settings, "first_person_adaptive_try2_enabled", False)
    monkeypatch.setattr(settings, "first_person_enrichment_window_enabled", False)


@pytest.fixture(autouse=True)
def _reset_public_response_caches():
    """/api/health and /api/capabilities reuse a rendered body for a few seconds (scaling audit
    2026-11-27). Reset both before every test so one test's result never answers the next."""
    health = sys.modules.get("app.api.health")
    if health is not None:
        health._public_health_cache.update(until=0.0, body=None, status=200)
        health._public_health_lock = None
    capabilities = sys.modules.get("app.api.capabilities")
    if capabilities is not None:
        capabilities._manifest_cache.update(until=0.0, body=None, etag=None)
    yield


@pytest.fixture(autouse=True)
def _flush_test_redis():
    """Clear the suite's Redis database between tests.

    Once conftest started resolving a REACHABLE Redis, the Redis-backed rate
    limiter began working — and six tests that had only ever passed because the
    limiter could not reach Redis started returning 429 (the admin limit is
    5/minute, and a test file makes more calls than that). They were green
    because a dependency was down, which is the opposite of reassuring:
    production has Redis.

    Flushing only the dedicated test database (_TEST_REDIS_DB), never /0.
    Best-effort — a missing or unreachable Redis must not fail a test that does
    not need one.
    """
    redis_url = _validate_test_redis_url(os.environ.get("REDIS_URL", ""))
    try:
        import redis as _redis

        client = _redis.from_url(redis_url)
        client.flushdb()
    except Exception:
        client = None
    yield
    try:
        if client is not None:
            client.flushdb()
            client.close()
    except Exception:
        pass


@pytest.fixture(scope="session", autouse=True)
def _audits_manifests_stay_clean():
    """A test must never write into the tracked repo tree (plan Tier 3 item 8).

    ``audits/manifests/`` is mounted read-only into the backend container. A manifest written
    there by a test run used to satisfy the startup publication gate on a developer machine,
    and the stray file then travelled with the tree. ``_isolate_publication_manifest_dir``
    redirects the setting; this fixture proves no other writer exists.
    """
    root = Path(__file__).resolve().parents[2] / "audits" / "manifests"

    def snapshot() -> dict[str, float]:
        if not root.is_dir():
            return {}
        return {p.name: p.stat().st_mtime for p in root.iterdir() if p.is_file()}

    before = snapshot()
    yield
    after = snapshot()
    if before != after:
        added = sorted(set(after) - set(before))
        changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        raise AssertionError(
            "a test wrote into audits/manifests/ (added="
            f"{added}, changed={changed}); point the writer at tmp_path instead"
        )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "relevance_real: exercises the real relevance gate (suite-wide stub does not apply)",
    )
    config.addinivalue_line(
        "markers",
        "answerability_real: exercises the real Phase 2 answerability gate "
        "(the suite-wide stub of _answerability_check does not apply)",
    )


@pytest.fixture(autouse=True)
def _answerability_gate_stub(request, monkeypatch):
    """Suite-wide default: the Phase 2 answerability gate answers YES.

    Existing first-person tests assert retrieval/ranking/citation mechanics
    under the production posture (first_person_answerability_check_enabled
    defaults to True); they construct pipelines WITHOUT an llm_service, which
    the gate rightly reads as indeterminate -> abstain (9 tests failed that way
    on 2026-09-30 before this stub, including one in tests/test_quote_weaver.py,
    which this phase may not edit). Rather than rewrite tests that are not about
    the gate, stub the verdict to YES so they keep measuring what they measure.

    The gate's own behavior — strict YES/NO parse, NO / indeterminate /
    timeout / missing-service abstention, flag-off equivalence — lives in
    tests/test_answerability_check.py, whose tests carry the
    ``answerability_real`` marker and bypass this stub.
    """
    if request.node.get_closest_marker("answerability_real"):
        return
    import services.first_person_pipeline as _fpp

    monkeypatch.setattr(
        _fpp,
        "_answerability_check",
        lambda query, llm_service, request_loop=None, token_sink=None, **kw: True,
    )

    async def _stub_async(query, llm_service, token_sink=None, **kw):
        return True

    monkeypatch.setattr(_fpp, "_async_answerability_check", _stub_async)


@pytest.fixture(autouse=True)
def _relevance_gate_stub(request, monkeypatch):
    """Suite-wide default: the relevance gate keeps the pipeline's top clip (index 0).

    Existing first-person tests measure retrieval/ranking/citation mechanics, not the
    (question, clip) relevance judgement. Tests of the gate itself carry the
    ``relevance_real`` marker and bypass this stub.
    """
    if request.node.get_closest_marker("relevance_real"):
        return
    import services.first_person_pipeline as _fpp

    def _stub_relevance(
        query,
        clips,
        llm_service,
        request_loop=None,
        token_sink=None,
        scores_out=None,
        **kw,
    ):
        if scores_out is not None:
            scores_out.extend([3] * len(clips))
        return 0

    monkeypatch.setattr(_fpp, "_relevance_select", _stub_relevance)


@pytest.fixture(autouse=True)
def _youtube_availability_offline(monkeypatch):
    """Suite-wide default: every video is available (FI-16 gate, no network).

    First-person fixtures use made-up video ids. The real oEmbed endpoint
    answers 400/404 for those, which the gate reads as "unavailable" and the
    pipeline then abstains. Tests about the gate itself patch
    ``services.first_person_pipeline.is_youtube_video_available`` or drive
    ``YouTubeAvailabilityService`` directly with a mocked httpx, so they are
    unaffected by this stub.
    """
    import services.first_person_pipeline as _fpp

    monkeypatch.setattr(_fpp, "is_youtube_video_available", lambda video_id: True)


@pytest.fixture(autouse=True)
def _clear_quote_weaver_scaffold_cache():
    """The framing cache is process-wide; tests must not see each other's LLM output."""
    try:
        from services import quote_weaver

        quote_weaver._SCAFFOLD_CACHE.clear()
    except Exception:  # pragma: no cover - import guard for partial environments
        pass
    yield


@pytest.fixture
def restore_auth_service_module():
    """Undo ``importlib.reload(services.auth_service)`` done inside a test.

    Why: reload re-executes the module body in the SAME module object, so
    ``get_current_user_from_supabase`` / ``require_aal2`` become NEW function objects while
    route modules imported earlier (``require_admin`` in first_person_local_review, the graph
    routes, ...) keep Depends() chains pointing at the OLD ones. Any later test that sets
    ``app.dependency_overrides[auth_service.get_current_user_from_supabase]`` then overrides a
    key nothing depends on and the real dependency answers 401/403. Restoring the original
    namespace after each reloading test keeps the function identities stable for the rest of
    the single-process run.
    """
    import services.auth_service as auth_module

    snapshot = dict(vars(auth_module))
    yield
    vars(auth_module).clear()
    vars(auth_module).update(snapshot)
