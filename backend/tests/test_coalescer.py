import asyncio
import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis

from app.coalescer import RedisCoalescer, _InMemoryCoalescer, build_coalescer

# Use the Redis container running on localhost for testing. Env-driven with a
# passwordless localhost fallback — never commit a Redis password.
REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL", "redis://localhost:6379/0")


def _redis_available() -> bool:
    try:
        client = redis.Redis.from_url(REDIS_TEST_URL, socket_connect_timeout=1, socket_timeout=1)
        return client.ping() is True
    except Exception:
        return False


_redis_up = _redis_available()


@pytest.mark.asyncio
async def test_in_memory_coalescer_concurrency():
    coalescer = _InMemoryCoalescer(ttl=5.0)
    call_count = 0

    async def dummy_task():
        nonlocal call_count
        await asyncio.sleep(0.1)
        call_count += 1
        return {"data": "success"}

    # Run multiple concurrent requests
    results = await asyncio.gather(
        coalescer.get_or_run("test_key", dummy_task),
        coalescer.get_or_run("test_key", dummy_task),
        coalescer.get_or_run("test_key", dummy_task),
    )

    assert len(results) == 3
    assert all(r == {"data": "success"} for r in results)
    assert call_count == 1  # Only run once


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_result", [False, True])
async def test_coalesced_chat_rechecks_governed_evidence_after_withdrawal(
    monkeypatch, graph_result
):
    from app.pipeline.result import PipelineResult
    from services import chat_evidence

    active = True

    async def citations_current(citations, *, verbatim=False, **_scope):
        return not citations or active

    monkeypatch.setattr(chat_evidence, "citations_current", citations_current)
    citations = [{"evidence_id": "withdrawn-span"}]
    if graph_result:
        warm_result = {"citations": [], "first_person_related_clips": citations}
    else:
        warm_result = PipelineResult(final_answer="Withdrawn teaching", citations=citations)
    fresh_result = PipelineResult(final_answer="No current evidence")
    run = AsyncMock(side_effect=[warm_result, fresh_result, warm_result])
    coalescer = _InMemoryCoalescer()
    resolve = chat_evidence.run_with_current_teaching_evidence

    assert await resolve(coalescer, "same-turn", run) is warm_result
    active = False
    assert await resolve(coalescer, "same-turn", run) is fresh_result
    with pytest.raises(chat_evidence.TeachingEvidenceUnavailable):
        await resolve(coalescer, "same-turn", run)
    fresh_run = AsyncMock(return_value=warm_result)
    with pytest.raises(chat_evidence.TeachingEvidenceUnavailable):
        await resolve(None, "same-turn", fresh_run)
    fresh_run.assert_awaited_once()


@pytest.mark.asyncio
async def test_current_evidence_preserves_official_web_lane_without_bypassing_teaching(monkeypatch):
    from services import chat_evidence

    monkeypatch.setattr(chat_evidence.settings, "canonical_chat_local_enabled", True)
    resolve = AsyncMock(return_value={})
    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", resolve)
    official = {
        "intent": "LIVE_LOGISTICS",
        "verification": {"method": "official_live_web_results", "passed": True},
        "citations": [{"source_url": "https://example.invalid/event"}],
    }

    assert await chat_evidence.pipeline_evidence_current(official)
    assert not await chat_evidence.pipeline_evidence_current({**official, "intent": "QUERY"})
    assert not await chat_evidence.pipeline_evidence_current(
        {**official, "citations": [{"evidence_id": "withdrawn-span"}]}
    )
    resolve.assert_awaited_once_with(["withdrawn-span"])


@pytest.mark.asyncio
async def test_in_memory_coalescer_cancellation_shield():
    """When the first caller of _InMemoryCoalescer is cancelled, the shared task must continue
    running and the second caller must receive the completed result (AMK-A-003)."""
    coalescer = _InMemoryCoalescer(ttl=5.0)
    call_count = 0
    work_started = asyncio.Event()

    async def slow_task():
        nonlocal call_count
        call_count += 1
        work_started.set()
        await asyncio.sleep(0.3)
        return {"result": "completed"}

    # Start caller 1 and caller 2 concurrently
    task1 = asyncio.create_task(coalescer.get_or_run("cancel_key", slow_task))
    await work_started.wait()
    task2 = asyncio.create_task(coalescer.get_or_run("cancel_key", slow_task))

    # Cancel caller 1 mid-execution
    task1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task1

    # Caller 2 must still receive the completed result and slow_task must only run once
    result2 = await task2
    assert result2 == {"result": "completed"}
    assert call_count == 1


@pytest.mark.skipif(not _redis_up, reason="Redis not reachable at test URL")
@pytest.mark.asyncio
async def test_redis_coalescer_concurrency():
    # Attempt to connect to the actual Redis instance on localhost
    coalescer = build_coalescer(REDIS_TEST_URL, ttl=5.0)

    # If build_coalescer falls back to in-memory, we can still test, but let's ensure we test RedisCoalescer if possible
    assert isinstance(coalescer, RedisCoalescer), (
        "RedisCoalescer should be built when Redis is available"
    )

    # Clean any leftover keys using tenant-aware namespace
    from services.tenant_context import TenantContext

    tenant_id = TenantContext.get()
    key = "test_redis_concurrency_key"
    await coalescer._redis.delete(
        f"coalesce:{tenant_id}:lock:{key}",
        f"coalesce:{tenant_id}:result:{key}",
        f"coalesce:{tenant_id}:list:{key}",
    )

    call_count = 0

    async def dummy_task():
        nonlocal call_count
        await asyncio.sleep(0.2)
        call_count += 1
        return {"value": 42}

    start_time = time.monotonic()

    # Run multiple concurrent requests
    results = await asyncio.gather(
        coalescer.get_or_run(key, dummy_task),
        coalescer.get_or_run(key, dummy_task),
        coalescer.get_or_run(key, dummy_task),
    )

    duration = time.monotonic() - start_time

    assert len(results) == 3
    assert all(r == {"value": 42} for r in results)
    assert call_count == 1  # Under coalescer, it should run exactly once

    # The followers should finish almost immediately after the leader finishes (duration ~ 0.2s)
    # 0ms wake-up latency test: check that followers didn't poll with a sleep wait loop but woke up immediately
    assert duration < 0.4, f"Total execution took too long: {duration}s"

    await coalescer.close()


@pytest.mark.skipif(not _redis_up, reason="Redis not reachable at test URL")
@pytest.mark.asyncio
async def test_redis_coalescer_leader_failure_takeover():
    coalescer = build_coalescer(REDIS_TEST_URL, ttl=5.0)
    assert isinstance(coalescer, RedisCoalescer)

    from services.tenant_context import TenantContext

    tenant_id = TenantContext.get()
    key = "test_redis_fail_key"
    await coalescer._redis.delete(
        f"coalesce:{tenant_id}:lock:{key}",
        f"coalesce:{tenant_id}:result:{key}",
        f"coalesce:{tenant_id}:list:{key}",
    )

    # Leader fails by raising an exception
    async def failing_task():
        await asyncio.sleep(0.1)
        raise ValueError("Leader failed")

    async def successful_task():
        return {"data": "recovered"}

    # Run the leader task (which fails)
    with pytest.raises(ValueError, match="Leader failed"):
        await coalescer.get_or_run(key, failing_task)

    # The follower should now be able to run and take over
    result = await coalescer.get_or_run(key, successful_task)
    assert result == {"data": "recovered"}

    await coalescer.close()


@pytest.mark.asyncio
async def test_redis_coalescer_degrades_to_memory_on_lock_acquire_failure():
    """Live chaos-testing discovery (2026-09-05): the lock-acquire SET NX was
    completely unguarded — a Redis outage raised uncaught from here, the
    FIRST thing orchestrate() touches per request, so every chat request
    failed before the pipeline even started. It must instead degrade to the
    in-memory coalescer and still run the actual work."""
    coalescer = RedisCoalescer.__new__(RedisCoalescer)
    coalescer._redis = MagicMock()
    coalescer._redis.set = AsyncMock(side_effect=redis.exceptions.ConnectionError("refused"))
    coalescer._ttl = 5
    coalescer._poll_interval = 0.1
    coalescer._max_wait = 5
    coalescer._memory_fallback = None

    async def task():
        return {"data": "ok"}

    result = await coalescer.get_or_run("degrade_key", task)
    assert result == {"data": "ok"}
    assert isinstance(coalescer._memory_fallback, _InMemoryCoalescer)

    # Once degraded, subsequent calls must go straight to the fallback
    # without touching the dead Redis client again.
    coalescer._redis.set.reset_mock()
    result2 = await coalescer.get_or_run("degrade_key_2", task)
    assert result2 == {"data": "ok"}
    coalescer._redis.set.assert_not_called()


@pytest.mark.asyncio
async def test_redis_coalescer_leader_returns_result_when_publish_fails():
    """Live chaos-testing discovery (2026-09-05): a Redis outage DURING
    result publication (after the real work already succeeded) used to
    propagate out of _leader_work and lose the leader's own already-computed
    good result — publishing for followers is an optimization, never a
    reason to discard the caller's own answer."""
    coalescer = RedisCoalescer.__new__(RedisCoalescer)
    coalescer._redis = MagicMock()
    coalescer._redis.set = AsyncMock(
        side_effect=[True, redis.exceptions.ConnectionError("refused mid-publish")]
    )
    coalescer._redis.rpush = AsyncMock()
    coalescer._redis.expire = AsyncMock()
    coalescer._redis.delete = AsyncMock()
    coalescer._ttl = 5
    coalescer._poll_interval = 0.1
    coalescer._max_wait = 5
    coalescer._memory_fallback = None

    async def task():
        return {"data": "computed-successfully"}

    # First .set() call is the lock acquire (succeeds); second is the result
    # publish (fails) — the leader must still return its own result.
    result = await coalescer.get_or_run("publish_fail_key", task)
    assert result == {"data": "computed-successfully"}


def test_coalesced_result_keeps_personalization_provenance_a_dataclass():
    """A waiter's reconstructed result must survive the orchestrator's asdict().

    The coalescer rebuilt answer_evidence and guidance_plan but left
    personalization_provenance a plain dict, so a signed-in seeker whose request
    was coalesced got HTTP 500 ("asdict() should be called on dataclass
    instances"). Seen in nightly load run 38161673563.
    """
    import json
    from dataclasses import asdict

    from app.pipeline.result import PersonalizationProvenance, PipelineResult

    provenance = PersonalizationProvenance(used=True, profile_preferences=True)
    original = PipelineResult(final_answer="Namaste", personalization_provenance=provenance)

    payload = json.loads(RedisCoalescer._serialize_result(original))
    rebuilt = RedisCoalescer._deserialize_result(payload)

    assert isinstance(rebuilt, PipelineResult)
    assert rebuilt.personalization_provenance == provenance
    assert asdict(rebuilt.personalization_provenance)["profile_preferences"] is True
