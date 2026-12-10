from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from enum import Enum
from typing import Any, Optional

from anyio import Semaphore as AsyncSemaphore

from app.context import correlation_id_var, queue_timing_var

logger = logging.getLogger(__name__)


def _queue_traceparent() -> str:
    """Capture only the W3C trace parent, never baggage or vendor state."""
    try:
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        carrier: dict[str, str] = {}
        TraceContextTextMapPropagator().inject(carrier)
        return carrier.get("traceparent", "")
    # OTel absent or misconfigured: import/attribute/type errors are the failure surface.
    except (ImportError, AttributeError, TypeError, ValueError):
        logger.debug("Unable to capture queue trace context")
        return ""


@contextlib.contextmanager
def _queue_execution_span(traceparent: str):
    """Start from the persisted parent, without inheriting worker baggage."""
    try:
        from opentelemetry import trace
        from opentelemetry.context import Context
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        parent = TraceContextTextMapPropagator().extract(
            {"traceparent": traceparent}, context=Context()
        )
        span_context = trace.get_tracer("mukthiguru.chat.queue").start_as_current_span(
            "chat.queue.execute",
            context=parent,
            kind=trace.SpanKind.CONSUMER,
            record_exception=False,
            set_status_on_exception=False,
        )
    except (ImportError, AttributeError, TypeError, ValueError):
        logger.debug("Unable to create queue trace span")
        yield
        return
    with span_context as span:
        try:
            yield
        except Exception:
            span.set_status(trace.StatusCode.ERROR)
            raise


class JobStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class QueueFullError(Exception):
    pass


# P1-1 (RP-A1): Redis-backed bound on concurrent QUEUED-path execution. The
# in-process semaphore caps direct requests per worker process; jobs drained
# from the queue execute outside that semaphore. This shared counter therefore
# limits queued-path execution alone, deployment-wide across every worker and
# replica sharing this Redis, at settings.max_concurrent_chat — it does not
# count or cap direct traffic. INCR-first is race-safe: a worker runs only
# when its own INCR returns <= cap. TTL bounds phantom occupancy when a worker
# dies between INCR and DECR (the stale-job sweeper marks such jobs FAILED
# without touching the counter).
_QUEUE_EXEC_INFLIGHT_KEY = "chat:queue_exec_inflight"
_QUEUE_EXEC_SLOT_TTL_S = 600


class _InMemoryRedisFallback:
    """Drop-in async-Redis-shaped fallback for JobQueueService.

    Production-audit follow-up (2026-09-05 live chaos testing): the entire
    chat job queue was hard-Redis-dependent with no fallback at all — a Redis
    outage 500'd every request (fixed short-term in app/api/chat.py with a
    503). This closes the gap properly: implements exactly the subset of the
    async-Redis interface JobQueueService actually calls (hgetall/hset/set/
    get/delete/expire/lrem/rpush/llen/lrange/scan/pipeline/eval/ping/close),
    backed by plain dicts guarded by one asyncio.Lock. `eval` special-cases
    the two named Lua scripts by identity (module-level constants, same
    objects the real Redis client is invoked with) to preserve the exact
    atomic claim/cancel semantics the real script gives.

    Single-process only — like AnonQuotaMemoryAdapter, this does not
    coordinate across pods/replicas. Once JobQueueService falls back to this,
    it stays on it for the process lifetime (matching the same "degrade and
    stay degraded" choice as AnonQuotaRedisAdapter) rather than attempting to
    detect Redis recovery mid-flight, which would risk split-brain between
    jobs recorded in each store.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.hashes: dict[str, dict[str, str]] = {}
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None

    async def hgetall(self, key: str) -> dict[str, str]:
        async with self._lock:
            return dict(self.hashes.get(key, {}))

    async def hset(self, key: str, *args, mapping: Optional[dict[str, Any]] = None) -> int:
        async with self._lock:
            target = self.hashes.setdefault(key, {})
            if mapping is not None:
                target.update({str(k): str(v) for k, v in mapping.items()})
            elif len(args) == 2:
                target[str(args[0])] = str(args[1])
            return 1

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: Optional[int] = None
    ) -> bool:
        async with self._lock:
            if nx and key in self.values:
                return False
            self.values[key] = value
            return True

    async def get(self, key: str) -> Optional[str]:
        async with self._lock:
            return self.values.get(key)

    async def delete(self, key: str) -> int:
        async with self._lock:
            self.hashes.pop(key, None)
            return 1 if self.values.pop(key, None) is not None else 0

    async def expire(self, key: str, seconds: int) -> bool:
        # Best-effort no-op: this store lives only as long as the process, and
        # TTL expiry exists in Redis mainly to bound cross-restart storage —
        # not correctness-critical for an in-memory fallback.
        return True

    async def incr(self, key: str) -> int:
        async with self._lock:
            current = int(self.values.get(key, "0") or "0") + 1
            self.values[key] = str(current)
            return current

    async def decr(self, key: str) -> int:
        async with self._lock:
            current = int(self.values.get(key, "0") or "0") - 1
            if current <= 0:
                self.values.pop(key, None)
                return 0
            self.values[key] = str(current)
            return current

    async def rpush(self, key: str, value: str) -> int:
        async with self._lock:
            lst = self.lists.setdefault(key, [])
            lst.append(value)
            return len(lst)

    async def lrem(self, key: str, count: int, value: str) -> int:
        async with self._lock:
            values = self.lists.setdefault(key, [])
            removed = 0
            retained: list[str] = []
            for item in values:
                if item == value and (count == 0 or removed < count):
                    removed += 1
                else:
                    retained.append(item)
            self.lists[key] = retained
            return removed

    async def llen(self, key: str) -> int:
        async with self._lock:
            return len(self.lists.get(key, []))

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        async with self._lock:
            values = self.lists.get(key, [])
            if end == -1:
                return list(values[start:])
            return list(values[start : end + 1])

    async def scan(self, cursor: int, match: str = "*", count: int = 100):
        # Single-pass scan: the in-memory dict is never large enough (bounded
        # by max_queue + job_ttl-scale job counts on one pod) to need real
        # cursor-based pagination.
        async with self._lock:
            prefix, _, suffix = match.partition("*")
            keys = [
                k
                for k in self.hashes
                if k.startswith(prefix) and (not suffix or k.endswith(suffix))
            ]
            return 0, keys

    def pipeline(self):
        return _InMemoryPipeline(self)

    async def eval(self, script: str, num_keys: int, *args) -> int:
        keys = list(args[:num_keys])
        argv = list(args[num_keys:])
        async with self._lock:
            if script is _CANCEL_LUA:
                meta_key, pending_key = keys
                expected, new_status, job_id = argv
                if self.hashes.get(meta_key, {}).get("status") != expected:
                    return 0
                self.hashes[meta_key]["status"] = new_status
                values = self.lists.setdefault(pending_key, [])
                if job_id in values:
                    values.remove(job_id)
                return 1
            if script is _CLAIM_LUA:
                meta_key = keys[0]
                expected, new_status, started_at = argv
                if self.hashes.get(meta_key, {}).get("status") != expected:
                    return 0
                self.hashes.setdefault(meta_key, {})["status"] = new_status
                self.hashes[meta_key]["started_at"] = started_at
                return 1
            if script is _DECR_SLOT_LUA:
                # Compare-and-decrement, mirroring _DECR_SLOT_LUA: missing or
                # nonpositive counter → 0 (and deleted if present), never a
                # negative or key-creating decrement.
                key = keys[0]
                raw = self.values.get(key)
                if raw is None:
                    return 0
                current = int(raw or "0")
                if current <= 0:
                    self.values.pop(key, None)
                    return 0
                current -= 1
                if current <= 0:
                    self.values.pop(key, None)
                    return 0
                self.values[key] = str(current)
                return current
            raise AssertionError(f"Unknown Lua script in in-memory fallback: {script[:60]!r}")


class _InMemoryPipeline:
    """Buffers hset/expire/rpush calls for one atomic-looking execute(), mirroring
    the subset of redis.asyncio pipeline usage in JobQueueService.enqueue()."""

    def __init__(self, store: _InMemoryRedisFallback) -> None:
        self._store = store
        self._ops: list[tuple[str, tuple, dict]] = []

    def hset(self, *args, **kwargs):
        self._ops.append(("hset", args, kwargs))
        return self

    def expire(self, *args, **kwargs):
        self._ops.append(("expire", args, kwargs))
        return self

    def rpush(self, *args, **kwargs):
        self._ops.append(("rpush", args, kwargs))
        return self

    async def execute(self) -> list:
        results = []
        for name, args, kwargs in self._ops:
            results.append(await getattr(self._store, name)(*args, **kwargs))
        self._ops.clear()
        return results


# Atomic QUEUED -> CANCELLED transition + pending-list removal. A cancel that
# races a worker's claim must either win cleanly (job never runs) or lose
# cleanly (job already claimed) — never overwrite a newer status.
_CANCEL_LUA = """
local status = redis.call('HGET', KEYS[1], 'status')
if status == ARGV[1] then
    redis.call('HSET', KEYS[1], 'status', ARGV[2])
    redis.call('LREM', KEYS[2], 1, ARGV[3])
    return 1
end
return 0
"""

# Atomic QUEUED -> PROCESSING claim. Only one worker (or a cancel) wins the
# transition; the loser skips the job instead of executing it twice.
_CLAIM_LUA = """
if redis.call('HGET', KEYS[1], 'status') == ARGV[1] then
    redis.call('HSET', KEYS[1], 'status', ARGV[2], 'started_at', ARGV[3])
    return 1
end
return 0
"""
_DECR_SLOT_LUA = """
local n = redis.call('GET', KEYS[1])
if not n then
    return 0
end
n = tonumber(n)
if n <= 0 then
    redis.call('DEL', KEYS[1])
    return 0
end
n = redis.call('DECR', KEYS[1])
if n <= 0 then
    redis.call('DEL', KEYS[1])
    return 0
end
return n
"""


class JobQueueService:
    """Bounded async queue with Redis-backed job storage.

    Design:
      - In-memory asyncio.Queue(maxsize) for light-fast dispatch
      - Redis hash for job metadata + result storage (survives restarts)
      - Semaphore for concurrency gating
      - Worker pool drains the queue and calls a user-supplied coroutine factory
    """

    def __init__(
        self,
        redis_url: str,
        max_queue: int = 20,
        max_concurrency: int = 3,
        job_ttl: int = 600,
    ) -> None:
        self._redis_url = redis_url
        self._max_queue = max_queue
        self._job_ttl = job_ttl
        self._lease_ttl = 300
        self._worker_instance_id = uuid.uuid4().hex
        self._semaphore = AsyncSemaphore(max_concurrency)
        self._queue: asyncio.Queue[str] | None = None
        self._redis: Any = None
        self._workers: list[asyncio.Task] = []
        self._running = False
        self._degraded_to_memory = False
        self._stale_sweeper: asyncio.Task | None = None

    async def _get_redis(self):
        if self._degraded_to_memory:
            return self._redis
        if self._redis is None:
            import redis.asyncio as aioredis

            self._redis = aioredis.from_url(
                self._redis_url, decode_responses=True, max_connections=32
            )
            try:
                await asyncio.wait_for(self._redis.ping(), timeout=5.0)
            except TimeoutError:
                logger.error("Redis ping timed out after 5s — connection may be stalled")
                raise
        return self._redis

    def _degrade_to_memory(self, exc: Exception) -> None:
        """Switch to the in-memory fallback store and stay on it.

        Production-audit follow-up (2026-09-05 live chaos testing): a Redis
        outage AFTER startup used to raise uncaught from inside enqueue(),
        500ing every /api/chat request (short-term-fixed in app/api/chat.py
        with a 503; this is the real fix). See _InMemoryRedisFallback's
        docstring for why this doesn't attempt to detect recovery mid-flight.
        """
        if self._degraded_to_memory:
            return
        logger.error(
            f"JobQueue: Redis unreachable ({exc}) — degrading to in-memory "
            f"job queue for the remainder of this process's lifetime. "
            f"Cross-pod job visibility and durability across restarts are "
            f"lost until the next deploy/restart with Redis healthy."
        )
        self._redis = _InMemoryRedisFallback()
        self._degraded_to_memory = True

    @staticmethod
    def _is_connection_error(exc: Exception) -> bool:
        """True for any Redis connectivity failure, including pool exhaustion.

        redis-py 7.x raises MaxConnectionsError (a ConnectionError subclass)
        when the pool is exhausted — a substring name-match on
        "ConnectionError"/"TimeoutError" misses it, so exhaustion re-raised
        at enqueue() and 500'd /api/chat above ~5 concurrent. isinstance()
        covers MaxConnectionsError plus every current and future
        ConnectionError subclass. redis.exceptions.TimeoutError is a
        *sibling* of ConnectionError (both extend RedisError), so it needs
        its own tuple entry alongside the builtin/asyncio TimeoutError.
        """
        try:
            from redis.exceptions import ConnectionError as RedisConnectionError
            from redis.exceptions import TimeoutError as RedisTimeoutError
        except ImportError:  # redis not installed (dependency-limited hosts)
            return isinstance(exc, TimeoutError)
        return isinstance(exc, (RedisConnectionError, RedisTimeoutError, TimeoutError))

    async def start(self, worker_factory: Callable) -> None:
        """Start worker pool.

        worker_factory is called as worker_factory(request_data, is_stream, job_id)
        and must return the result dict (for sync) or None (for stream).
        """
        self._running = True
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue)
        r = await self._get_redis()
        # Sweep BEFORE recovering `pending`: a job whose worker was SIGKILLed
        # (not gracefully cancelled) never reaches _process_job's finally
        # block, so it stays claimed (status=processing, lease held) with no
        # path back to a terminal state -- GET /api/jobs/{id} would poll
        # "processing" forever. Found 2026-09-18 ruthless audit (AMK-C-002),
        # live-reproduced: this exact crash class hit 3 times in one session
        # (thread exhaustion, host-memory OOM, ONNX/torch bad_alloc).
        swept = await self._sweep_stale_processing_jobs()
        pending = await r.lrange("job_queue:pending", 0, -1)
        recovered = 0
        for job_id in pending:
            try:
                self._queue.put_nowait(job_id)
                recovered += 1
            except asyncio.QueueFull:
                break
        for i in range(self._semaphore.value):
            worker = asyncio.create_task(self._worker_loop(worker_factory, i))
            self._workers.append(worker)
        # Also sweep periodically, not just at startup -- a peer worker
        # process dying (in a multi-replica deployment) is invisible to this
        # process's own start() but still leaves a stuck job for clients of
        # THIS process to poll.
        self._stale_sweeper = asyncio.create_task(self._stale_sweep_loop())
        logger.info(
            f"JobQueue: started {len(self._workers)} workers, "
            f"recovered {recovered}/{len(pending)} pending jobs, "
            f"failed {swept} stale-processing job(s) from a prior crash"
        )

    async def _stale_sweep_loop(self) -> None:
        """Periodic safety net for AMK-C-002 beyond the one-time startup sweep."""
        try:
            while self._running:
                await asyncio.sleep(self._lease_ttl)
                try:
                    await self._sweep_stale_processing_jobs()
                except Exception as e:
                    logger.warning(f"JobQueue: stale-processing sweep failed (non-fatal): {e}")
        except asyncio.CancelledError:
            pass

    async def _sweep_stale_processing_jobs(self) -> int:
        """Fail (not silently re-run) any job stuck in PROCESSING past the
        lease TTL with no worker still owning it -- a lease expiring is the
        signal that the worker that claimed it is gone, since a live worker
        would still hold it. Marking FAILED rather than re-queueing is the
        deliberate choice: silently re-running a chat job means re-calling
        the LLM, an unbounded cost/latency surprise the client never asked
        for. A clear failure lets the client's own retry logic decide.
        """
        r = await self._get_redis()
        failed = 0
        cursor = 0
        now = time.time()
        while True:
            cursor, keys = await r.scan(cursor, match="job:*:meta", count=200)
            for key in keys:
                meta = await r.hgetall(key)
                if not meta or meta.get("status") != JobStatus.PROCESSING.value:
                    continue
                started = self._safe_float(meta.get("dispatch_started_at")) or self._safe_float(
                    meta.get("claimed_at")
                )
                if started is None or (now - started) < self._lease_ttl:
                    continue  # lease not yet expired -- a live worker may still own it
                job_id = key[len("job:") : -len(":meta")]
                # Atomic PROCESSING -> FAILED, same pattern as the claim script,
                # so two sweepers (or a sweeper racing a slow-but-alive worker
                # that finishes right at this instant) cannot both act on it.
                marked = await r.eval(
                    _CLAIM_LUA,
                    1,
                    key,
                    JobStatus.PROCESSING.value,
                    JobStatus.FAILED.value,
                    str(now),
                )
                if marked:
                    await r.hset(
                        key,
                        mapping={"completed_at": str(now)},
                    )
                    await r.set(
                        f"job:{job_id}:error",
                        "Worker process was lost while this job was running "
                        "(crash or restart). Please retry your request.",
                    )
                    await r.lrem("job_queue:pending", 1, job_id)
                    failed += 1
                    logger.warning(
                        f"JobQueue: {job_id} was stuck PROCESSING with an expired "
                        f"lease (worker crash) -- marked FAILED so the client's "
                        f"poll resolves instead of hanging"
                    )
            if cursor == 0:
                break
        return failed

    async def stop(self) -> None:
        self._running = False
        if self._stale_sweeper:
            self._stale_sweeper.cancel()
            await asyncio.gather(self._stale_sweeper, return_exceptions=True)
            self._stale_sweeper = None
        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        if self._redis:
            await self._redis.close()
            self._redis = None
        logger.info("JobQueue: stopped")

    @property
    def queue_size(self) -> int:
        return self._queue.qsize() if self._queue is not None else 0

    @property
    def max_queue(self) -> int:
        return self._max_queue

    async def _enqueue_via(
        self, r: Any, job_id: str, request_data: dict, user_id: str, is_stream: bool
    ) -> int:
        """The actual write sequence, run against whichever client (real Redis
        or the in-memory fallback) `r` is. Split out of enqueue() so a Redis
        connection failure partway through can retry the same sequence
        against the fallback instead of leaving a half-written job."""
        now = time.time()
        pipe = r.pipeline()
        pipe.hset(
            f"job:{job_id}:meta",
            mapping={
                "status": JobStatus.QUEUED.value,
                "user_id": user_id,
                "is_stream": "1" if is_stream else "0",
                "created_at": str(now),
                "admitted_at": str(now),
                "correlation_id": str(correlation_id_var.get() or "-")[:128],
                "traceparent": _queue_traceparent(),
                "request_data": json.dumps(request_data),
            },
        )
        pipe.expire(f"job:{job_id}:meta", self._job_ttl)
        pipe.rpush("job_queue:pending", job_id)
        pipe.expire("job_queue:pending", self._job_ttl)
        await pipe.execute()
        return await r.llen("job_queue:pending")

    async def enqueue(
        self,
        request_data: dict,
        user_id: str,
        is_stream: bool = False,
    ) -> tuple[str, int]:
        """Enqueue a job. Returns (job_id, queue_position). Raises QueueFullError if queue is full."""
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        r = await self._get_redis()
        try:
            queue_position = await self._enqueue_via(r, job_id, request_data, user_id, is_stream)
        except Exception as exc:
            if not self._is_connection_error(exc):
                raise
            # production-audit follow-up: retry the SAME write against the
            # in-memory fallback rather than losing this job entirely. A
            # concurrent task may have already degraded us (its _degrade call
            # won the race) — in that case self._redis IS the fallback, so
            # retry against it instead of re-raising a 500.
            if not self._degraded_to_memory:
                self._degrade_to_memory(exc)
            r = self._redis
            queue_position = await self._enqueue_via(r, job_id, request_data, user_id, is_stream)
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue)
        try:
            self._queue.put_nowait(job_id)
        except asyncio.QueueFull:
            await r.lrem("job_queue:pending", 1, job_id)
            await r.delete(f"job:{job_id}:meta")
            raise QueueFullError("Server is busy. Please try again shortly.")
        # Privacy: no user id in logs (anon ids carry a signed payload); the job id joins the turn.
        logger.info(
            f"JobQueue: enqueued {job_id} (stream={is_stream}, queue_position={queue_position})"
        )
        return job_id, queue_position

    async def queue_depth(self) -> int:
        """Return the current number of pending jobs in the queue."""
        try:
            r = await self._get_redis()
            if r is not None:
                return int(await r.llen("job_queue:pending") or 0)
        except (OSError, RuntimeError, ValueError, TypeError, TimeoutError):
            pass
        return int(self._queue.qsize()) if self._queue is not None else 0

    @staticmethod
    def _admitted_tenant(meta: dict) -> str | None:
        from services.tenant_context import get_tenant_id_from_user

        owner = meta.get("user_id")
        if not owner or owner == "anonymous":
            return None
        try:
            admission = json.loads(meta.get("request_data") or "{}")
        except (TypeError, ValueError):
            return None
        user = admission.get("user") if isinstance(admission, dict) else None
        if not isinstance(user, dict) or user.get("id") != owner:
            return None
        metadata = user.get("app_metadata", {})
        if not isinstance(metadata, dict):
            return None
        for scope in (user, metadata):
            if "tenant_id" in scope:
                tenant = scope["tenant_id"]
                if not isinstance(tenant, str) or not tenant.strip():
                    return None
        return get_tenant_id_from_user(user)

    async def get_job(self, job_id: str) -> Optional[dict]:
        r = await self._get_redis()
        meta = await r.hgetall(f"job:{job_id}:meta")
        if not meta:
            return None
        result_raw = await r.get(f"job:{job_id}:result")
        error_raw = await r.get(f"job:{job_id}:error")
        return {
            "job_id": job_id,
            "status": meta.get("status", "unknown"),
            "created_at": float(meta.get("created_at", 0)),
            "started_at": self._safe_float(meta.get("started_at")),
            "completed_at": self._safe_float(meta.get("completed_at")),
            "user_id": meta.get("user_id", ""),
            "tenant_id": self._admitted_tenant(meta),
            "result": json.loads(result_raw) if result_raw else None,
            "error": error_raw,
        }

    async def list_jobs(self, limit: int = 100) -> list[dict]:
        """List all active (non-expired) jobs. Returns most recent first."""
        r = await self._get_redis()
        pending_ids = await r.lrange("job_queue:pending", 0, -1)
        pending_set = set(pending_ids)
        cursor = 0
        jobs: list[dict] = []
        while True:
            cursor, keys = await r.scan(cursor, match="job:*:meta", count=200)
            for key in keys:
                job_id = key.replace("job:", "").replace(":meta", "")
                meta = await r.hgetall(key)
                if meta:
                    jobs.append(
                        {
                            "job_id": job_id,
                            "status": meta.get("status", "unknown"),
                            "user_id": meta.get("user_id", ""),
                            "created_at": float(meta.get("created_at", 0)),
                            "is_stream": meta.get("is_stream") == "1",
                            "queue_position": (pending_ids.index(job_id) + 1)
                            if job_id in pending_set
                            else None,
                        }
                    )
            if not cursor:
                break
        jobs.sort(key=lambda j: j["created_at"], reverse=True)
        return jobs[:limit]

    async def cancel_job(self, job_id: str) -> bool:
        r = await self._get_redis()
        meta = await r.hgetall(f"job:{job_id}:meta")
        if not meta:
            return False
        cancelled = await r.eval(
            _CANCEL_LUA,
            2,
            f"job:{job_id}:meta",
            "job_queue:pending",
            JobStatus.QUEUED.value,
            JobStatus.CANCELLED.value,
            job_id,
        )
        if cancelled:
            logger.info(f"JobQueue: cancelled {job_id}")
        else:
            logger.debug("JobQueue: cancel skipped %s (no longer queued)", job_id)
        return bool(cancelled)

    async def get_request_data(self, job_id: str) -> dict:
        """Return the raw request_data payload for a job, or {} if gone."""
        r = await self._get_redis()
        meta = await r.hgetall(f"job:{job_id}:meta")
        if not meta:
            return {}
        try:
            return json.loads(meta.get("request_data", "{}"))
        except (json.JSONDecodeError, TypeError):
            return {}

    async def _worker_loop(self, worker_factory: Callable, worker_id: int) -> None:
        while self._running:
            try:
                job_id = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            async with self._semaphore:
                await self._process_job(job_id, worker_factory, worker_id)
            self._queue.task_done()

    async def _release_lease(self, redis_client: Any, lease_key: str, owner: str) -> None:
        """Release only this worker's lease; never delete a newer owner's lock."""
        if await redis_client.get(lease_key) == owner:
            await redis_client.delete(lease_key)

    def _exec_slot_cap(self) -> int:
        from app.config import settings

        return max(1, int(settings.max_concurrent_chat))

    async def _acquire_exec_slot(self, r: Any) -> bool | None:
        """Claim one shared execution slot.

        True = slot held (caller must release); False = cap reached, back
        off; None = counter broken, run unbounded without releasing.
        Fail-open on counter errors (log once): a broken counter must degrade
        to the old unbounded behavior, never shed chat that Redis could still
        queue. Crisis bypass is decided by the caller (no slot taken at all).
        Review 2026-10-14: expiry is set only when this INCR owns the key
        (count returns <= 1 — the fresh-key case of 1, plus any stale
        nonpositive leftover the decrement script should have deleted).
        Refreshing on every INCR lets steady traffic keep leaked slots
        (crashed workers) alive indefinitely. Tradeoff: a job
        legitimately running past the TTL sees the counter reset beneath it
        (brief over-admission); the per-process worker semaphore still bounds
        local execution, and real jobs run seconds against a 600 s TTL.
        """
        try:
            current = await r.incr(_QUEUE_EXEC_INFLIGHT_KEY)
            if current <= 1:
                try:
                    await r.expire(_QUEUE_EXEC_INFLIGHT_KEY, _QUEUE_EXEC_SLOT_TTL_S)
                except Exception:
                    # Best-effort rollback of the INCR above. The Lua-backed
                    # decrement keeps delete-at-zero semantics — a raw DECR can
                    # leave a stale "0"/negative key that never re-arms its TTL
                    # (the ``current <= 1`` gate above would never fire again).
                    try:
                        await self._decr_exec_slot(r)
                    except Exception as decr_exc:
                        logger.debug("JobQueue: exec-slot rollback decrement failed: %s", decr_exc)
                    raise
        except Exception as exc:
            logger.warning("JobQueue: exec-slot counter unavailable, running unbounded: %s", exc)
            return None
        if current > self._exec_slot_cap():
            try:
                await self._decr_exec_slot(r)
            except Exception as exc:
                logger.warning("JobQueue: exec-slot backoff decrement failed: %s", exc)
            return False
        return True

    async def _release_exec_slot(self, r: Any) -> None:
        try:
            await self._decr_exec_slot(r)
        except Exception as exc:
            logger.warning("JobQueue: exec-slot release failed (TTL bounds it): %s", exc)

    @staticmethod
    async def _decr_exec_slot(r: Any) -> int:
        """Atomically decrement the shared exec counter, deleting the key at zero or below.

        A plain DECR creates the key when missing and can leave it negative
        (double release) or at "0" with no TTL refresh path — the next INCR
        then neither re-arms expiry (``current <= 1`` gate) nor reflects
        reality. The Lua script is compare-and-decrement (missing or
        nonpositive → 0, delete-if-present, never a transient negative); the
        in-memory fallback and the test double implement the same semantics
        under their locks.
        """
        return int(await r.eval(_DECR_SLOT_LUA, 1, _QUEUE_EXEC_INFLIGHT_KEY))

    def _record_job_cost(self, accumulator, request_data: dict, is_stream: bool) -> None:
        """Record what this job actually spent. Never raises — accounting must
        not be able to fail a job that already produced an answer."""
        try:
            if not accumulator or (accumulator.tokens_in <= 0 and accumulator.tokens_out <= 0):
                return
            from services.cost_tracker import get_cost_tracker
            from services.tenant_context import get_tenant_id_from_user

            user = request_data.get("user") or {}
            tracked_cost = accumulator.cost_usd + accumulator.estimated_cost_usd
            endpoint = "/api/chat/stream" if is_stream else "/api/chat"
            logger.info(
                "CHAT_COST endpoint=%s model=%s tokens_in=%d tokens_out=%d cost_usd=%.6f",
                endpoint,
                accumulator.model,
                accumulator.tokens_in,
                accumulator.tokens_out,
                tracked_cost,
            )
            get_cost_tracker().record(
                tenant_id=get_tenant_id_from_user(user),
                user_id=str(user.get("id") or request_data.get("user_id") or "anonymous"),
                session_id=str(
                    request_data.get("session_id")
                    or (request_data.get("chat_body") or {}).get("session_id")
                    or ""
                ),
                model=accumulator.model,
                provider=accumulator.provider,
                tokens_in=accumulator.tokens_in,
                tokens_out=accumulator.tokens_out,
                endpoint=endpoint,
                cost_override=tracked_cost if tracked_cost > 0 else None,
            )
        except Exception as exc:
            logger.warning("JobQueue: failed to record job cost: %s", exc)

    async def _process_job(self, job_id: str, worker_factory: Callable, worker_id: int) -> None:
        r = await self._get_redis()
        meta = await r.hgetall(f"job:{job_id}:meta")
        if not meta or meta.get("status") in {
            JobStatus.CANCELLED.value,
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
        }:
            return

        lease_key = f"job:{job_id}:lease"
        lease_owner = f"{self._worker_instance_id}:{worker_id}"
        lease_acquired = await r.set(
            lease_key,
            lease_owner,
            nx=True,
            ex=self._lease_ttl,
        )
        if not lease_acquired:
            logger.debug("JobQueue worker %s skipped leased job %s", worker_id, job_id)
            return

        remove_from_pending = True
        slot_held = False  # set True only once _acquire_exec_slot grants a slot
        try:
            # Re-read after acquiring the lease so a cancelled or terminal job is
            # never resurrected by a competing worker that observed stale metadata.
            meta = await r.hgetall(f"job:{job_id}:meta")
            if not meta or meta.get("status") in {
                JobStatus.CANCELLED.value,
                JobStatus.COMPLETED.value,
                JobStatus.FAILED.value,
            }:
                return

            is_stream = meta.get("is_stream", "0") == "1"
            # P1-1: bound concurrent queued execution BEFORE claiming. The
            # claim below is irrevocable (QUEUED -> PROCESSING), so the slot
            # check must come first; on False the job stays QUEUED and cycles
            # through the local queue until a slot frees (see re-queue below).
            # Crisis jobs take no slot and are never backed off (RP-A2).
            early_request_data: dict = {}
            try:
                early_request_data = json.loads(meta.get("request_data", "{}") or "{}")
            except Exception:
                early_request_data = {}
            is_crisis_job = False
            try:
                from app.pipeline.stages.distress_stage import has_severe_crisis_keywords

                chat_text = (early_request_data.get("chat_body") or {}).get("user_message", "")
                is_crisis_job = bool(chat_text and has_severe_crisis_keywords(str(chat_text)))
            except Exception as exc:
                logger.debug("JobQueue: crisis pre-screen failed, treating as non-crisis: %s", exc)
            slot: bool | None = True
            if not is_crisis_job:
                slot = await self._acquire_exec_slot(r)
                slot_held = slot is True
            if slot is False:
                # Backed off: the job was never claimed, so it must stay in
                # the durable pending list (remove_from_pending=False) — the
                # local requeue below only re-drives it in this process.
                remove_from_pending = False
                await self._release_lease(r, lease_key, lease_owner)
                if self._queue is not None:
                    # Nonblocking retries only: awaiting queue capacity here
                    # would park this worker while siblings need it to drain.
                    # After queue.get() freed a slot, put_nowait essentially
                    # always succeeds; if the queue is still full (racing
                    # requeues), the job stays durable-pending and start()
                    # recovery re-drives it after a restart.
                    for _ in range(5):
                        try:
                            self._queue.put_nowait(job_id)
                            break
                        except asyncio.QueueFull:
                            await asyncio.sleep(0.1)
                    else:
                        logger.warning(
                            "JobQueue worker %s: local queue still full, marking %s FAILED with retryable error",
                            worker_id,
                            job_id,
                        )
                        # CAS QUEUED -> FAILED so a concurrent cancel (or any other
                        # terminal transition that landed during the requeue
                        # retries) is never clobbered back to FAILED — the
                        # error key is written only on a won race.
                        marked = await r.eval(
                            _CLAIM_LUA,
                            1,
                            f"job:{job_id}:meta",
                            JobStatus.QUEUED.value,
                            JobStatus.FAILED.value,
                            str(time.time()),
                        )
                        if marked:
                            await r.set(
                                f"job:{job_id}:error",
                                "Server busy: local execution queue full (retryable)",
                            )
                            await r.hset(
                                f"job:{job_id}:meta",
                                mapping={
                                    "completed_at": str(time.time()),
                                },
                            )
                            await r.expire(f"job:{job_id}:error", self._job_ttl)
                            remove_from_pending = True
                            await r.lrem("job_queue:pending", 1, job_id)
                        else:
                            logger.debug(
                                "JobQueue worker %s: %s left queued state during backoff"
                                " — skipping failure mark",
                                worker_id,
                                job_id,
                            )
                await asyncio.sleep(0.5)
                return
            # Atomic QUEUED -> PROCESSING claim: the final authority on whether
            # a cancel (or a competing worker) already took the job. A failed
            # claim means the job must not run.
            claimed = await r.eval(
                _CLAIM_LUA,
                1,
                f"job:{job_id}:meta",
                JobStatus.QUEUED.value,
                JobStatus.PROCESSING.value,
                str(time.time()),
            )
            if not claimed:
                logger.debug(
                    "JobQueue worker %s: %s no longer queued — skipping", worker_id, job_id
                )
                # No release here: slot_held flows to the finally below, which
                # releases exactly once. Releasing here AND there double-DECRs
                # the shared counter (review 2026-10-14).
                return
            claimed_at = time.time()
            request_data = json.loads(meta.get("request_data", "{}"))
            dispatch_started_at = time.time()
            await r.hset(
                f"job:{job_id}:meta",
                mapping={
                    "claimed_at": str(claimed_at),
                    "dispatch_started_at": str(dispatch_started_at),
                },
            )
            worker_correlation_id = str(meta.get("correlation_id") or "-")[:128]
            queue_timing = {
                "admitted_at": self._safe_float(meta.get("created_at")) or dispatch_started_at,
                "claimed_at": claimed_at,
                "dispatch_started_at": dispatch_started_at,
                "correlation_id": worker_correlation_id,
            }
            ingress_ms = self._safe_float(request_data.get("_ingress_ms"))
            if ingress_ms:  # present only with LOG_TURN_TRACE_ENABLED; trace only
                queue_timing["ingress_ms"] = ingress_ms
            queue_token = queue_timing_var.set(queue_timing)
            # Logging only: worker log lines carry the enqueuing request's id.
            correlation_token = correlation_id_var.set(worker_correlation_id)
            # Token/cost accounting has to live HERE, not on the HTTP handler.
            # /api/chat enqueues and returns 202 immediately, so the handler's
            # accumulator was always read before a single token had been spent —
            # which is why per-query cost had no data in the default queued
            # configuration. This is where the LLM work actually happens.
            from services.cost_tracker import TokenAccumulator, token_accumulator_var

            accumulator = TokenAccumulator()
            cost_token = token_accumulator_var.set(accumulator)
            try:
                with _queue_execution_span(str(meta.get("traceparent") or "")):
                    result = await worker_factory(request_data, is_stream, job_id)
            finally:
                queue_timing_var.reset(queue_token)
                correlation_id_var.reset(correlation_token)
                try:
                    self._record_job_cost(accumulator, request_data, is_stream)
                finally:
                    token_accumulator_var.reset(cost_token)
            published_at = time.time()
            # AMK-F-004 / PROD-OPS-05: Record per-node stage latency on completion
            if isinstance(result, dict) and "node_timings" in result:
                from app.metrics import PIPELINE_STAGE_LATENCY

                for stage_name, timing_ms in (result.get("node_timings") or {}).items():
                    if timing_ms is not None:
                        try:
                            PIPELINE_STAGE_LATENCY.labels(stage=str(stage_name)).observe(
                                float(timing_ms) / 1000.0
                            )
                        except (ValueError, TypeError):
                            pass
            if not is_stream:
                await r.set(f"job:{job_id}:result", json.dumps(result, default=str))
            result_trace_id = result.get("trace_id") if isinstance(result, dict) else None
            completion_mapping = {
                "status": JobStatus.COMPLETED.value,
                "completed_at": str(published_at),
                "result_published_at": str(published_at),
            }
            if result_trace_id:
                completion_mapping["trace_id"] = str(result_trace_id)[:128]
            await r.hset(f"job:{job_id}:meta", mapping=completion_mapping)
            if not is_stream:
                await r.expire(f"job:{job_id}:result", self._job_ttl)
            logger.info(f"JobQueue worker {worker_id}: completed {job_id}")
        except asyncio.CancelledError:
            # Shutdown must leave the job recoverable; start() re-enqueues IDs
            # that remain in the durable pending list on the next process.
            remove_from_pending = False
            await r.hset(
                f"job:{job_id}:meta",
                mapping={
                    "status": JobStatus.QUEUED.value,
                    "started_at": "",
                },
            )
            logger.info("JobQueue worker %s returned %s to queued on shutdown", worker_id, job_id)
            raise
        except Exception as e:
            logger.error(f"JobQueue worker {worker_id}: {job_id} failed: {e}")
            await r.set(f"job:{job_id}:error", str(e))
            await r.hset(
                f"job:{job_id}:meta",
                mapping={
                    "status": JobStatus.FAILED.value,
                    "completed_at": str(time.time()),
                },
            )
            await r.expire(f"job:{job_id}:error", self._job_ttl)
        finally:
            if slot_held:
                await self._release_exec_slot(r)
            await self._release_lease(r, lease_key, lease_owner)
            if remove_from_pending:
                await r.lrem("job_queue:pending", 1, job_id)

    @staticmethod
    def _safe_float(val: Optional[str]) -> Optional[float]:
        if val is None:
            return None
        try:
            return float(val)
        except (ValueError, TypeError):
            return None
