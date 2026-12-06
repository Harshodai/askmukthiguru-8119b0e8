"""Cross-service outage matrix for the governed chat and teaching runtime (§26.3.8, §26.9.6).

WHAT IS REAL AND WHAT IS FIXTURE-BACKED
- Real production code: FirstPersonPipeline (context retrieval, relevance and answerability
  gates, exact cache), FirstPersonBridgeStage._abstain, app.answer_contract, app.grounding,
  chat_evidence + EvidenceGovernanceStore (the registry read path), AnonQuotaRedisAdapter,
  RedisBackedRateLimiter, EvidenceGovernanceStore.dispatch_one, the drain_evidence_outbox
  Celery task body, and the Memgraph sizing and expansion helpers.
- Fixture-backed (no network, no Docker, no provider spend): every store and provider. Qdrant,
  Memgraph, Redis, the PostgREST registry client and the LLM are in-process fakes or mocks
  that raise the failure under test. The outbox lease table is a small in-memory model of the
  claim/complete/fail RPC contract, NOT the SQL functions; the real-database lease proof lives
  in the integration runners.
- What this does NOT prove: that a real Qdrant/Redis/PostgREST process produces these same
  exception types on the wire. The exception classes are the ones the clients raise.

THE MATRIX (one cell per row, each asserts outcome, grounding_state and a recorded cause):
  qdrant_down / qdrant_timeout   -> honest abstain, cause=system_unavailable, counter + log
  memgraph_down                  -> graph-only features degrade, evidence path unchanged, flag
  redis_down (cache/quota/rate)  -> cache miss, bounded in-process quota/limiter, counter/flag
  registry_down (PostgREST)      -> fail closed: no clip, no citation; abstain system_unavailable
  llm_timeout / llm_5xx          -> relevance_indeterminate (never relevance_below_min)
  outbox_worker_crash            -> lease expires, replay applies the event once

Never flip FIRST_PERSON_LLM_FALLBACK_ENABLED here: every cell asserts the fail-closed default.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.answer_contract import abstain_cause
from app.config import settings
from app.grounding import grounding_state_for
from app.metrics import ABSTAIN_CAUSE_TOTAL, ANON_QUOTA_DEGRADED_MODE
from app.pipeline.stages.first_person_bridge import FirstPersonBridgeStage
from services.evidence_governance import EvidenceGovernanceStore, EvidenceGovernanceUnavailable
from services.first_person_pipeline import FirstPersonPipeline
from tests.test_first_person_bridge import _bridge_gates, _container, _ctx  # noqa: F401
from tests.test_first_person_pipeline import _clip_with, mock_redis, mock_store  # noqa: F401
from tests.test_provider_outage_honest_message_2026_11_20 import (
    _FailingLLM,
    _http_error,
    _pipeline,
)


def _cause_count(cause: str) -> float:
    """Current value of the abstain-cause counter, so each cell asserts a delta."""
    return ABSTAIN_CAUSE_TOTAL.labels(cause=cause)._value.get()


async def _bridge_abstain(*, status: str, reason: str | None, error: str | None = None):
    """Run the production abstain builder and return the public PipelineResult.

    Why: every cell must prove the USER-VISIBLE outcome, and the bridge's _abstain is the one
    place that maps a pipeline verdict to copy, verification and the cause metric.
    """
    ctx = _ctx(_container(), msg="How do I calm an anxious mind?")
    return await FirstPersonBridgeStage()._abstain(ctx, status, reason=reason, error=error)


def _assert_honest_system_abstain(result) -> None:
    """The shared contract for any cell where a dependency, not the corpus, failed."""
    assert result.citations == []
    assert result.model_used is None  # zero generation: fail closed, never improvise
    assert result.verification["passed"] is False  # a check that could not run is not a pass
    assert result.verification["abstain_cause"] == "system_unavailable"
    assert result.route_metadata["abstain_cause"] == "system_unavailable"
    assert result.route_metadata["abstain_copy_key"] == "abstain.system_unavailable"
    # Honest copy: asks the seeker to try again; never claims "no teaching exists".
    assert "asking again" in result.final_answer.lower()
    assert "verified verbatim teaching" not in result.final_answer
    assert grounding_state_for(result) == "abstained"


@pytest.fixture(autouse=True)
def _fail_closed_posture(monkeypatch):
    """Pin the owner's binding directive for every cell (invariant 21)."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)


# --------------------------------------------------------------------------------------
# Cell 1: Qdrant unavailable or timing out
# --------------------------------------------------------------------------------------
_QDRANT_FAILURES = [
    pytest.param(RuntimeError("Qdrant connection dropped"), id="qdrant_down_runtime"),
    pytest.param(ConnectionError("connection refused"), id="qdrant_down_refused"),
    pytest.param(httpx.ConnectError("all connection attempts failed"), id="qdrant_down_httpx"),
    pytest.param(TimeoutError("qdrant read timeout"), id="qdrant_timeout"),
    pytest.param(httpx.ReadTimeout("read timed out"), id="qdrant_timeout_httpx"),
]


@pytest.mark.parametrize("failure", _QDRANT_FAILURES)
@pytest.mark.asyncio
async def test_qdrant_outage_abstains_as_system_unavailable(failure, monkeypatch, caplog):
    store = MagicMock()
    store.collection = "first_person_v13_shadow"
    ctx_store = MagicMock()
    ctx_store.retrieve.side_effect = failure
    pipeline = FirstPersonPipeline(
        store=store,
        redis_client=MagicMock(),
        serene_mind_engine=MagicMock(),
        context_store=ctx_store,
    )
    # Production posture: harness on and terminal, so there is no legacy fall-through.
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_terminal_enabled", True)
    before = _cause_count("system_unavailable")

    with caplog.at_level(logging.ERROR):
        res = await pipeline._serve_from_context_harness(
            query="what is suffering",
            query_dense_vector=[0.1] * 128,
            query_sparse_vector=None,
            teacher_id=None,
            max_clips=3,
            retrieval_query="what is suffering",
            language="en",
            cache_bypass=True,
            request_allow_state="",
            request_block_state="",
            fp_llm_tokens=[],
            _ans_box={},
            start_time=time.monotonic(),
        )

    # Pipeline verdict: terminal abstain that carries the cause, not a plain "no clip".
    assert res is not None and res.status == "abstained" and res.citations == []
    assert res.error == f"context_retrieval_error:{type(failure).__name__}"
    assert abstain_cause(res.status, res.abstain_reason, res.answerability, res.error) == (
        "system_unavailable"
    )
    # The cause is recorded in the log with the exception type...
    assert f"Context store retrieval FAILED ({type(failure).__name__}" in caplog.text
    # ...and the user-visible result plus metric agree.
    bridged = await _bridge_abstain(status=res.status, reason=res.abstain_reason, error=res.error)
    _assert_honest_system_abstain(bridged)
    assert _cause_count("system_unavailable") == before + 1


def test_production_posture_is_terminal_so_qdrant_outage_cannot_fall_through():
    """If this flipped, a Qdrant outage would fall through to the legacy store."""
    from services.first_person_serving_contract import PRODUCTION_POSTURE

    assert PRODUCTION_POSTURE["FIRST_PERSON_CONTEXT_TERMINAL_ENABLED"] == "true"


# --------------------------------------------------------------------------------------
# Cell 2: Memgraph unavailable
# --------------------------------------------------------------------------------------
def test_memgraph_down_sizing_degrades_with_recorded_cause(caplog):
    """Sizing is advisory (candidate pool size). The decision carries the cause as its flag."""
    from services.first_person_graph_sizing import MemgraphHarnessSizer

    class _DownDriver:
        def session(self):
            raise ConnectionError("memgraph bolt refused")

    with caplog.at_level(logging.DEBUG):
        decision = MemgraphHarnessSizer(driver=_DownDriver()).calculate_candidate_size_sync(
            ["span-1"], "what is suffering"
        )

    assert decision.reason == "fallback_error_ConnectionError"  # degraded flag with the cause
    assert decision.k >= 1  # a bounded deterministic pool, the turn is not dropped
    # Lane 3 (2026-12-04) moved these failures to one WARNING line plus the
    # guru_graph_degraded_total counter; assert the recorded cause, not old wording.
    assert "[FPGraph] degraded stage=" in caplog.text
    assert "ConnectionError" in caplog.text


def test_memgraph_down_concept_expansion_returns_no_concepts_without_raising(monkeypatch, caplog):
    import services.first_person_graph_expansion as expansion

    async def _boom(*_a, **_k):
        raise ConnectionError("memgraph bolt refused")

    monkeypatch.setattr(
        "app.dependencies.get_container", lambda: SimpleNamespace(neo4j_driver=object())
    )
    monkeypatch.setattr("rag.kg_expansion.expand_query_via_kg", _boom)

    with caplog.at_level(logging.DEBUG):
        concepts = expansion.expand_query_concepts("what is suffering", timeout_s=1.0)

    assert concepts == []
    # Lane 3 (2026-12-04) moved these failures to one WARNING line plus the
    # guru_graph_degraded_total counter; assert the recorded cause, not old wording.
    assert "[FPGraph] degraded stage=" in caplog.text
    assert "ConnectionError" in caplog.text


def test_memgraph_down_keeps_primary_qdrant_contexts_unchanged(monkeypatch, caplog):
    """Graph expansion only ADDS candidates: an outage must leave the vector winners intact,
    and must not widen the evidence set with anything unverified."""
    import services.first_person_pipeline as fp_module

    monkeypatch.setattr(settings, "first_person_graph_expansion_enabled", True)
    monkeypatch.setattr(settings, "first_person_enrichment_window_enabled", False)
    monkeypatch.setattr(settings, "first_person_okf_expansion_enabled", False)
    monkeypatch.setattr(settings, "first_person_teaching_unit_graph_enabled", False)

    def _down(*_a, **_k):
        raise ConnectionError("memgraph bolt refused")

    monkeypatch.setattr(fp_module, "expand_query_concepts", _down)
    ctx_store = MagicMock()
    pipeline = FirstPersonPipeline(
        store=MagicMock(), redis_client=MagicMock(), context_store=ctx_store
    )
    primary = [SimpleNamespace(spans=(), parent=SimpleNamespace(parent_unit_id="p1"))]

    with caplog.at_level(logging.DEBUG):
        out = pipeline._expand_context_candidates(
            primary,
            ctx_store=ctx_store,
            query_dense_vector=[0.1],
            query_sparse_vector=None,
            retrieval_query="what is suffering",
            teacher_id="",
            max_clips=3,
            max_spans=3,
        )

    assert out == primary
    ctx_store.retrieve.assert_not_called()  # no concept-filtered retrieval was attempted
    # Lane 3 (2026-12-04) moved these failures to one WARNING line plus the
    # guru_graph_degraded_total counter; assert the recorded cause, not old wording.
    assert "[FPGraph] degraded stage=" in caplog.text
    assert "ConnectionError" in caplog.text


# --------------------------------------------------------------------------------------
# Cell 3: Redis unavailable (exact cache, anonymous quota, rate limiter)
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("op", ["get", "set"])
def test_redis_down_exact_cache_is_a_miss_not_an_error(op, caplog):
    from redis.exceptions import ConnectionError as RedisConnectionError

    redis = MagicMock()
    redis.get.side_effect = RedisConnectionError("redis down")
    redis.set.side_effect = RedisConnectionError("redis down")
    pipeline = FirstPersonPipeline(store=MagicMock(), redis_client=redis)

    with caplog.at_level(logging.WARNING):
        if op == "get":
            assert pipeline.check_exact_cache("what is suffering") is None  # live path runs
            assert "Redis exact cache lookup failed" in caplog.text
        else:
            data = {"citations": [], "status": "abstained", "answer_text": "x"}
            assert pipeline.set_exact_cache("what is suffering", data) is None  # never raises
            assert "Redis exact cache set failed" in caplog.text


@pytest.mark.asyncio
async def test_redis_down_anon_quota_degrades_to_bounded_memory_with_counter(monkeypatch):
    from redis.exceptions import RedisError

    from services.anon_quota_redis import AnonQuotaRedisAdapter

    redis = MagicMock()
    redis.eval = AsyncMock(side_effect=RedisError("down"))
    redis.zrange = AsyncMock(side_effect=RedisError("down"))
    adapter = AnonQuotaRedisAdapter(redis)
    before = ANON_QUOTA_DEGRADED_MODE.labels(event="check_and_record")._value.get()

    results = [await adapter.check_and_record("sess-outage", 10, 3600.0, 30.0) for _ in range(5)]

    degraded_limit = int(settings.anon_quota_degraded_limit)
    # Bounded, never fail-open: the in-process window caps at the conservative degraded limit.
    assert [r.allowed for r in results[:degraded_limit]] == [True] * degraded_limit
    assert results[degraded_limit].allowed is False
    assert ANON_QUOTA_DEGRADED_MODE.labels(event="check_and_record")._value.get() >= before + 1
    assert await adapter._is_degraded("sess-outage") is True  # the degraded flag


def test_redis_down_sync_rate_limiter_enters_bounded_fallback_and_flags_it(caplog):
    """Regression for a real misreport: the sync path used to return (True, 0.0) on a mid-flight
    Redis error, an unbounded silent bypass. It must engage the bounded fallback instead."""
    from app.security_utils import RedisBackedRateLimiter

    limiter = RedisBackedRateLimiter(redis_url="redis://127.0.0.1:1/0", ttl=60.0, max_requests=1)
    limiter._fallback_active = False  # as if Redis had been healthy at connect time
    limiter._redis = object()

    def _broken(_key, _now):
        raise TimeoutError("redis transport unavailable")

    limiter._redis_is_allowed = _broken
    limiter._maybe_reconnect = lambda: None  # keep the 30 s reconnect probe out of the cell

    with caplog.at_level(logging.WARNING):
        first = limiter.is_allowed("auth_rl:ip:outage:1", now=100.0)
        second = limiter.is_allowed("auth_rl:ip:outage:1", now=100.5)

    assert first == (True, 0.0)
    assert second[0] is False  # bounded, not an open gate
    assert limiter._fallback_active is True  # the degraded flag
    assert "using process-local fallback" in caplog.text


# --------------------------------------------------------------------------------------
# Cell 4: PostgreSQL / PostgREST registry unavailable -> fail closed
# --------------------------------------------------------------------------------------
def _enforce_registry(monkeypatch) -> None:
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed-outage-matrix")


def _good_clip() -> dict:
    return {"evidence_id": "ev-1", "verbatim_text": "x", "is_verbatim": True}


class _RegistryClient:
    """PostgREST client stand-in whose rpc(...).execute() raises or returns a bad body."""

    def __init__(self, *, error: BaseException | None = None, data=None):
        self._error, self._data = error, data

    def rpc(self, *_a, **_k):
        outer = self

        class _Call:
            def execute(self_inner):
                if outer._error is not None:
                    raise outer._error
                return SimpleNamespace(data=outer._data)

        return _Call()


_REGISTRY_FAILURES = [
    pytest.param(None, id="client_unconfigured"),
    pytest.param(_RegistryClient(error=httpx.ConnectError("postgrest down")), id="connect_error"),
    pytest.param(_RegistryClient(error=_http_error(503)), id="postgrest_5xx"),
    pytest.param(_RegistryClient(error=httpx.ReadTimeout("slow")), id="read_timeout"),
    pytest.param(_RegistryClient(data={"not": "a list"}), id="malformed_body"),
]


@pytest.mark.parametrize("client", _REGISTRY_FAILURES)
@pytest.mark.asyncio
async def test_registry_outage_fails_closed_and_abstains_as_system_unavailable(
    client, monkeypatch, caplog
):
    from services import chat_evidence

    _enforce_registry(monkeypatch)
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: client)
    before = _cause_count("system_unavailable")

    with caplog.at_level(logging.WARNING):
        # Real read path: chat_evidence -> resolve_active_candidates -> EvidenceGovernanceStore.
        kept = await chat_evidence.filter_current_verbatim_clips([_good_clip()])
        current = await chat_evidence.citations_current([_good_clip()], verbatim=True)

    assert kept == []  # no candidate survives an unreadable registry
    assert current is False  # an assembled answer is never authorized by a failed read
    assert "failing closed" in caplog.text and "validation unavailable" in caplog.text
    # User-visible outcome of the bridge's post-assembly withdrawal guard (both call sites).
    bridged = await _bridge_abstain(status="served", reason="canonical_evidence_unavailable")
    _assert_honest_system_abstain(bridged)
    assert _cause_count("system_unavailable") == before + 1


@pytest.mark.asyncio
async def test_registry_timeout_fails_closed(monkeypatch, caplog):
    """The 3 s bound in chat_evidence: a hung registry must not stall or authorize the turn."""
    from services import chat_evidence

    _enforce_registry(monkeypatch)

    async def _hang(_ids, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", _hang)

    async def _instant_timeout(awaitable, timeout):
        awaitable.close()  # the real wait_for cancels it; do not leave a pending coroutine
        raise TimeoutError

    monkeypatch.setattr(chat_evidence.asyncio, "wait_for", _instant_timeout)
    with caplog.at_level(logging.WARNING):
        assert await chat_evidence.filter_current_verbatim_clips([_good_clip()]) == []
        assert await chat_evidence.citations_current([_good_clip()], verbatim=True) is False
    assert "unavailable" in caplog.text


def test_registry_outage_error_type_is_the_governance_unavailable_class(monkeypatch):
    """resolve() must surface a typed error (not a bare Exception) so callers fail closed."""
    store = EvidenceGovernanceStore(_RegistryClient(data={"not": "a list"}))
    with pytest.raises(EvidenceGovernanceUnavailable):
        store.resolve(["ev-1"], corpus_id="c", tenant_id="t")


def test_canonical_evidence_unavailable_reason_is_system_unavailable():
    """Regression for a real misreport (fixed in app/answer_contract.py): this reason used to
    map to no_evidence, telling the seeker no teaching exists when the check had not run."""
    assert abstain_cause("served", "canonical_evidence_unavailable", None) == "system_unavailable"


# --------------------------------------------------------------------------------------
# Cell 5: LLM provider timeout or 5xx on the relevance and answerability gates
# --------------------------------------------------------------------------------------
_LLM_FAILURES = [
    pytest.param(TimeoutError("deadline"), id="llm_timeout"),
    pytest.param(httpx.ReadTimeout("provider read timeout"), id="llm_timeout_httpx"),
    pytest.param(_http_error(500), id="llm_500"),
    pytest.param(_http_error(502), id="llm_502"),
    pytest.param(_http_error(503), id="llm_503"),
]


@pytest.mark.answerability_real
@pytest.mark.relevance_real
@pytest.mark.parametrize("failure", _LLM_FAILURES)
def test_relevance_gate_failure_abstains_indeterminate_never_below_min(
    failure,
    mock_store,  # noqa: F811
    mock_redis,  # noqa: F811
    monkeypatch,
):
    """The scorer failing must read as 'the check did not run', not 'the clip scored low'."""
    # Isolate the relevance gate: the answerability gate is exercised in the next test.
    monkeypatch.setattr(settings, "first_person_answerability_check_enabled", False)
    pipeline = _pipeline(mock_store, mock_redis, monkeypatch, _FailingLLM(failure))
    monkeypatch.setattr(settings, "first_person_answerability_check_enabled", False)
    before = _cause_count("system_unavailable")

    res = pipeline.execute(query="How do I calm an anxious mind?", query_dense_vector=[1.0, 0.0])

    assert res.status == "abstained" and res.citations == []
    assert res.abstain_reason != "relevance_below_min"
    assert res.abstain_reason == "relevance_indeterminate"
    assert abstain_cause(res.status, res.abstain_reason, res.answerability) == "system_unavailable"
    assert _cause_count("system_unavailable") == before  # counted by the bridge, not here


@pytest.mark.answerability_real
@pytest.mark.relevance_real
@pytest.mark.parametrize("failure", _LLM_FAILURES)
@pytest.mark.asyncio
async def test_llm_outage_user_visible_outcome_through_the_bridge(
    failure,
    mock_store,  # noqa: F811
    mock_redis,  # noqa: F811
    monkeypatch,
):
    import app.pipeline.stages.first_person_bridge as bridge_module

    pipeline = _pipeline(mock_store, mock_redis, monkeypatch, _FailingLLM(failure))
    monkeypatch.setattr(bridge_module, "_fp_pipeline", lambda container: pipeline)
    before = _cause_count("system_unavailable")

    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg="How do I calm my mind?"))

    _assert_honest_system_abstain(result)
    assert "Suffering is resistance" not in result.final_answer  # no clip leaks on a failed gate
    assert _cause_count("system_unavailable") == before + 1


# --------------------------------------------------------------------------------------
# Cell 6: outbox projection worker crash mid-delivery (lease replay)
# --------------------------------------------------------------------------------------
class _WorkerCrash(BaseException):
    """Process death: BaseException so dispatch_one's `except Exception` does not run, exactly
    like a SIGKILL where neither fail_evidence_delivery nor complete_evidence_delivery is sent."""


class _LeaseTable:
    """In-memory model of the claim/complete/fail evidence-delivery RPC contract."""

    def __init__(self, event_ids: list[str]):
        self.now = 1000.0
        self.rows = {
            i + 1: {"id": i + 1, "event": e, "status": "pending", "token": None, "expires": 0.0}
            for i, e in enumerate(event_ids)
        }
        self.calls: list[str] = []
        self._seq = 0

    def rpc(self, name: str, params: dict):
        self.calls.append(name)
        table = self

        class _Call:
            def execute(self_inner):
                return SimpleNamespace(data=table._dispatch(name, params))

        return _Call()

    def _dispatch(self, name: str, p: dict):
        if name == "claim_evidence_delivery":
            for row in self.rows.values():
                leased_live = row["status"] == "leased" and row["expires"] > self.now
                if row["status"] != "done" and not leased_live:
                    self._seq += 1
                    row.update(
                        status="leased",
                        token=f"tok-{self._seq}",
                        expires=self.now + p["p_lease_seconds"],
                    )
                    return [
                        {"id": row["id"], "event_id": row["event"], "delivery_token": row["token"]}
                    ]
            return []
        row = self.rows[p["p_id"]]
        owns_live_lease = row["token"] == p["p_token"] and row["expires"] > self.now
        if name == "complete_evidence_delivery":
            if not owns_live_lease:
                return False  # lease expired or taken over: the ack is refused
            row["status"] = "done"
            return True
        if name == "fail_evidence_delivery":
            row["status"] = "pending"  # released for retry, error type recorded
            row["error"] = p["p_error"]
            return True
        raise AssertionError(name)


class _IdempotentProjection:
    """Stands in for a projection target keyed by the stable event id."""

    def __init__(self, *, crash_first: bool = False, fail_first: bool = False):
        self.applied: dict[str, int] = {}
        self.calls = 0
        self._crash_first, self._fail_first = crash_first, fail_first

    def apply(self, delivery: dict) -> None:
        self.calls += 1
        if self._crash_first and self.calls == 1:
            self.applied[delivery["event_id"]] = 1  # side effect landed, ack never sent
            raise _WorkerCrash
        if self._fail_first and self.calls == 1:
            raise RuntimeError("projection failed")
        self.applied[delivery["event_id"]] = 1  # idempotent upsert keyed by event id


def test_outbox_worker_crash_mid_delivery_replays_after_lease_expiry():
    table = _LeaseTable(["evt-1"])
    store = EvidenceGovernanceStore(table)
    target = _IdempotentProjection(crash_first=True)

    with pytest.raises(_WorkerCrash):
        store.dispatch_one("qdrant", target.apply, lease_seconds=120)
    # Crash: no fail and no complete were sent, the row is still leased, nothing is lost.
    assert table.calls == ["claim_evidence_delivery"]
    assert store.dispatch_one("qdrant", target.apply) is False  # lease still live: no double work

    table.now += 121  # lease expires
    assert store.dispatch_one("qdrant", target.apply, lease_seconds=120) is True  # replay
    assert table.rows[1]["status"] == "done"
    assert target.calls == 2
    assert target.applied == {"evt-1": 1}  # applied exactly once in effect (idempotent by event id)
    assert store.dispatch_one("qdrant", target.apply) is False  # nothing left


def test_outbox_handler_error_is_recorded_and_retried_not_acknowledged():
    table = _LeaseTable(["evt-1"])
    store = EvidenceGovernanceStore(table)
    target = _IdempotentProjection(fail_first=True)

    with pytest.raises(RuntimeError, match="projection failed"):
        store.dispatch_one("memgraph", target.apply)
    assert table.rows[1]["status"] == "pending"
    assert table.rows[1]["error"] == "RuntimeError"  # cause recorded on the delivery row
    assert "complete_evidence_delivery" not in table.calls

    assert store.dispatch_one("memgraph", target.apply) is True
    assert target.applied == {"evt-1": 1}


def test_outbox_stale_worker_ack_after_takeover_is_refused():
    table = _LeaseTable(["evt-1"])
    store = EvidenceGovernanceStore(table)
    results: dict[str, object] = {}

    def slow_worker_handler(delivery: dict) -> None:
        # While worker A is "hung" inside its handler, the lease expires and worker B replays.
        table.now += 121
        results["b_acked"] = store.dispatch_one("qdrant", target_b.apply, lease_seconds=120)

    target_b = _IdempotentProjection()
    with pytest.raises(EvidenceGovernanceUnavailable, match="lease expired"):
        store.dispatch_one("qdrant", slow_worker_handler, lease_seconds=120)

    assert results["b_acked"] is True  # the live lease holder wins
    assert table.rows[1]["status"] == "done"
    assert target_b.applied == {"evt-1": 1}


def _patch_drain_environment(monkeypatch, table: _LeaseTable, *, qdrant_apply, memgraph_down: bool):
    """Wire drain_evidence_outbox to the fake lease table and fake projections."""
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed-outage-matrix")
    monkeypatch.setattr(settings, "canonical_evidence_memgraph_projection_enabled", memgraph_down)
    monkeypatch.setattr(settings, "canonical_evidence_okf_projection_enabled", False)
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: table)
    monkeypatch.setattr(
        "app.dependencies.get_container",
        lambda: SimpleNamespace(qdrant_client=object(), memgraph_driver=object()),
    )
    monkeypatch.setattr(
        "services.embedding_service.get_embedding_service",
        lambda: SimpleNamespace(encode_single=lambda _t: [0.0]),
    )

    class _Qdrant:
        def __init__(self, *_a, **_k):
            self.apply = qdrant_apply

    class _MemgraphDown:
        def __init__(self, *_a, **_k):
            pass

        def verify_target(self):
            raise ConnectionError("memgraph bolt refused")

        def apply(self, _delivery):  # pragma: no cover - never reached when verify fails
            raise AssertionError("must not deliver to an unverified target")

    monkeypatch.setattr(
        "services.evidence_adapters.qdrant_projection.GovernedQdrantProjection", _Qdrant
    )
    monkeypatch.setattr(
        "services.evidence_adapters.memgraph_projection.GovernedMemgraphProjection", _MemgraphDown
    )


def test_drain_task_isolates_a_down_memgraph_target_and_logs_the_cause(monkeypatch, caplog):
    from tasks.evidence_outbox_tasks import drain_evidence_outbox

    table = _LeaseTable(["evt-1"])
    qdrant = _IdempotentProjection()
    _patch_drain_environment(monkeypatch, table, qdrant_apply=qdrant.apply, memgraph_down=True)

    # Changed 2026-12-04 (§26.3.8): the drain used to return {"qdrant": 1, "memgraph": 0} and
    # report Celery SUCCESS. It now still delivers Qdrant first, then fails the task so the
    # outage is visible to Celery failure metrics.
    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="memgraph"):
        drain_evidence_outbox.run()

    # Qdrant still delivered; the Memgraph target logged the cause.
    assert qdrant.applied == {"evt-1": 1}
    assert "Evidence outbox memgraph delivery failed: ConnectionError" in caplog.text


def test_drain_task_projection_crash_leaves_delivery_unacknowledged(monkeypatch, caplog):
    from tasks.evidence_outbox_tasks import drain_evidence_outbox

    table = _LeaseTable(["evt-1"])
    qdrant = _IdempotentProjection(fail_first=True)
    _patch_drain_environment(monkeypatch, table, qdrant_apply=qdrant.apply, memgraph_down=False)

    # Changed 2026-12-04 (§26.3.8): a failed projection now raises at the end of the drain
    # instead of returning {"qdrant": 0} as a Celery success.
    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="qdrant"):
        drain_evidence_outbox.run()
    assert "Evidence outbox qdrant delivery failed: RuntimeError" in caplog.text
    assert table.rows[1]["status"] == "pending"  # released for the next beat, never lost

    assert drain_evidence_outbox.run() == {"qdrant": 1}  # recovery on the next drain
    assert qdrant.applied == {"evt-1": 1}
