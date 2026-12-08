"""Flag-on/off end-to-end through FirstPersonPipeline.execute (OPEN-ENG-29).

Same seams as tests/test_first_person_context_serving.py (mock context store,
patched rights/YouTube checks); the canonical registry reads are patched.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

import tests.test_first_person_canonical_adapter as adapter_fixtures
from app.config import settings
from domain.first_person_context import clip_text_hash
from services.first_person_pipeline import FirstPersonPipeline
from tests.test_first_person_canonical_adapter import (
    CORPUS,
    EVIDENCE_ID,
    TENANT,
    _active,
    _record,
    _span,
)

# Reuse the serving suite's autouse fixtures (harness on, rights/YouTube patched).
from tests.test_first_person_context_serving import (  # noqa: F401
    _reset_env,
    _synthetic_rights_register,
    make_test_context,
)

# The adapter fixtures' one-liner fails the Tier-2 content gate (>= 15 words), so
# serve a longer quote; their builders read TEXT at call time, so patching it is enough.
TEXT = (
    "Stillness reveals the movement of thought, and when you simply watch that movement "
    "without fighting it, the mind settles and the heart opens on its own."
)


@pytest.fixture(autouse=True)
def _long_text(monkeypatch):
    monkeypatch.setattr(adapter_fixtures, "TEXT", TEXT)


def _pipeline(monkeypatch, *, flag: bool, rows=None, active=None):
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", flag)

    async def _resolve(ids, **kw):
        return {EVIDENCE_ID: _active()} if active is None else active

    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _resolve)
    monkeypatch.setattr(
        FirstPersonPipeline,
        "_load_canonical_rows",
        staticmethod(lambda ids: {EVIDENCE_ID: _record()} if rows is None else rows),
    )

    # citations_current is the existing delivery fence; this suite is about the adapter.
    async def _current(*a, **k):
        return True

    monkeypatch.setattr("services.chat_evidence.citations_current", _current)

    store = Mock()
    store.retrieve.return_value = [make_test_context([_span()])]
    # Explicit scope on the store, as a real scoped FirstPersonContextStore has.
    store._tenant_id, store._corpus_id = TENANT, CORPUS
    store._is_frozen_legacy_pnk_collection = lambda: False
    legacy = Mock()
    legacy.search_hybrid.return_value = []
    legacy.collection = "first_person_v9"
    p = FirstPersonPipeline(store=legacy, serene_mind_engine=Mock(), context_store=store)
    p._serene_mind.assess_distress.return_value = None
    return p


def _run(p):
    return p.execute(
        query="What does stillness reveal?",
        query_dense_vector=[0.1] * 1024,
        teacher_id="preethaji",
        cache_bypass=True,
    )


def test_flag_off_baseline_serves_without_source_id(monkeypatch):
    result = _run(_pipeline(monkeypatch, flag=False))
    # No calibration profile => served as "weak_match" (related, not direct).
    assert result.status == "weak_match"
    assert result.answer_text == TEXT
    # Today's behaviour: the span as retrieved carries no canonical source_id.
    assert "source_id" not in result.citations[0]


def test_flag_on_valid_canonical_row_serves_with_canonical_source_id(monkeypatch):
    on = _run(_pipeline(monkeypatch, flag=True))
    off = _run(_pipeline(monkeypatch, flag=False))
    assert on.status == "weak_match" and on.answer_text == TEXT
    cit = on.citations[0]
    assert cit["source_id"] == "fixture-source"
    assert (cit["tenant_id"], cit["corpus_id"]) == (TENANT, CORPUS)
    # Same quote, same window; the adapter adds identity, it never alters content.
    for key in ("verbatim_text", "start_ms", "end_ms", "video_id", "source_span_id"):
        assert cit[key] == off.citations[0][key]


DRIFT = "Stillness reveals a different thought entirely, and the quote no longer matches."


@pytest.mark.parametrize("case", ["missing_row", "inactive", "drifted_text"])
def test_flag_on_missing_or_drifted_registry_abstains(monkeypatch, case):
    kwargs = {}
    if case == "missing_row":
        kwargs["rows"] = {}
    elif case == "inactive":
        kwargs["active"] = {}
    else:
        drifted = _span(verbatim_text=DRIFT, source_text_hash=clip_text_hash(DRIFT))
        kwargs["rows"] = {
            EVIDENCE_ID: _record(
                provenance={
                    "source_artifact_sha256": _record().provenance["source_artifact_sha256"],
                    "first_person_span": drifted.model_dump(mode="json"),
                }
            )
        }
    result = _run(_pipeline(monkeypatch, flag=True, **kwargs))
    assert result.citations == []
    assert result.answer_text == "No verified first-person discourse found for this question."


def test_flag_on_registry_timeout_abstains(monkeypatch):
    """A hung registry read must fail closed (reason canonical_adapter), not hang."""
    import asyncio

    p = _pipeline(monkeypatch, flag=True)
    monkeypatch.setattr("services.first_person_pipeline._CANONICAL_ADAPTER_TIMEOUT_S", 0.05)

    async def _hang(ids, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _hang)
    result = _run(p)
    assert result.citations == []
    assert result.answer_text == "No verified first-person discourse found for this question."


def test_strict_mode_bypasses_exact_cache_and_revalidates_each_turn(monkeypatch):
    p = _pipeline(monkeypatch, flag=True)
    p._redis = Mock()
    p._redis.get.return_value = b'{"status":"success"}'
    result = p.execute(
        query="What does stillness reveal?",
        query_dense_vector=[0.1] * 1024,
        teacher_id="preethaji",
        cache_bypass=False,
    )
    assert result.answer_text == TEXT and result.cached is not True
    p._redis.get.assert_not_called()
    p._redis.setex.assert_not_called()
    monkeypatch.setattr(FirstPersonPipeline, "_load_canonical_rows", staticmethod(lambda ids: {}))
    stale = p.execute(
        query="What does stillness reveal?",
        query_dense_vector=[0.1] * 1024,
        teacher_id="preethaji",
        cache_bypass=False,
    )
    assert stale.citations == []
    assert stale.status == "abstained"


def test_flag_change_rekeys_exact_cache(monkeypatch):
    p = _pipeline(monkeypatch, flag=False)
    off = p._serving_policy_fingerprint("allow", "block")
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    assert p._serving_policy_fingerprint("allow", "block") != off


@pytest.mark.asyncio
async def test_strict_mode_rejects_evidence_idless_legacy_clips(monkeypatch):
    from services.chat_evidence import citations_current, filter_current_verbatim_clips

    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    legacy = {"video_id": "test", "verbatim_text": TEXT}
    assert await filter_current_verbatim_clips([legacy]) == []
    assert not await citations_current([legacy], verbatim=True)


@pytest.mark.asyncio
async def test_strict_mode_bypasses_outer_chat_cache_reads_and_writes(monkeypatch):
    from types import SimpleNamespace

    from app.pipeline.stages.cache_stage import CacheCheckStage, CacheUpdateStage

    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    ctx = SimpleNamespace(route_metadata={})
    assert await CacheCheckStage().run(ctx) is None
    assert await CacheUpdateStage().run(ctx) is None
    assert ctx.route_metadata["cache_policy"] == "canonical_adapter_bypass"


def test_strict_mode_fails_closed_when_context_harness_declines(monkeypatch):
    p = _pipeline(monkeypatch, flag=True)
    monkeypatch.setattr(p, "_serve_from_context_harness", AsyncMock(return_value=None))
    p._serve_from_legacy_store = Mock(side_effect=AssertionError("legacy path called"))
    result = _run(p)
    assert result.status == "abstained" and result.citations == []
    p._serve_from_legacy_store.assert_not_called()


def test_flag_on_end_to_end_with_real_citations_current_delivers_canonical_span(monkeypatch):
    """Real chat_evidence.citations_current + _canonical_adapt_spans delivers valid canonical spans."""
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")

    async def _resolve(ids, **kw):
        assert kw["tenant_id"] == TENANT
        assert kw["corpus_id"] == CORPUS
        assert kw["require_explicit_scope"] is True
        return {EVIDENCE_ID: _active()}

    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _resolve)
    monkeypatch.setattr("services.chat_evidence.resolve_active_candidates", _resolve)
    monkeypatch.setattr(
        FirstPersonPipeline,
        "_load_canonical_rows",
        staticmethod(lambda ids: {EVIDENCE_ID: _record()}),
    )

    store = Mock()
    store.retrieve.return_value = [make_test_context([_span()])]
    store._tenant_id, store._corpus_id = TENANT, CORPUS
    store._is_frozen_legacy_pnk_collection = lambda: False
    legacy = Mock()
    legacy.search_hybrid.return_value = []
    legacy.collection = "first_person_v9"
    p = FirstPersonPipeline(store=legacy, serene_mind_engine=Mock(), context_store=store)
    p._serene_mind.assess_distress.return_value = None

    result = _run(p)
    assert result.status == "weak_match"
    assert result.answer_text == TEXT
    assert len(result.citations) == 1
    cit = result.citations[0]
    assert (cit["evidence_id"], cit["source_id"], cit["tenant_id"], cit["corpus_id"]) == (
        EVIDENCE_ID,
        "fixture-source",
        TENANT,
        CORPUS,
    )


@pytest.mark.asyncio
async def test_outer_cache_flag_transitions_off_to_on_and_on_to_off(monkeypatch):
    from types import SimpleNamespace

    from app.pipeline.stages.cache_stage import CacheCheckStage, CacheUpdateStage

    # off -> on: legacy entry in exact_cache must NOT replay once canonical adapter is enabled
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", False)
    exact_cache = Mock()
    exact_cache.get.return_value = {
        "response": TEXT,
        "intent": "QUERY",
        "citations": [{"video_id": "vid1", "verbatim_text": TEXT}],
        "route_metadata": {"fp_served": True},
    }
    container = SimpleNamespace(
        exact_cache=exact_cache,
        semantic_cache=None,
        guardrails=SimpleNamespace(check_output=AsyncMock(return_value={"blocked": False})),
    )
    ctx = SimpleNamespace(
        container=container,
        # Vector tier misses so the stamped exact-cache entry is what gets judged.
        coordinator=SimpleNamespace(_check_vector_cache=AsyncMock(return_value=None)),
        request=SimpleNamespace(),
        user_msg="What does stillness reveal?",
        query_for_embedding="What does stillness reveal?",
        preferred_lang="en",
        is_indic=False,
        user_id="u1",
        user={"id": "u1"},
        assistant_scope=None,
        assistant_authorized=True,
        cache_bypass=False,
        incognito=False,
        personalization_eligible=False,
        assistant_config_present=False,
        chat_body_messages=[],
        state={},
        cache_key="k1",
        route_metadata={},
        preclassified_reason=None,
        trace_id="t1",
    )
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    assert await CacheCheckStage().run(ctx) is None
    assert ctx.route_metadata["cache_policy"] == "canonical_adapter_bypass"
    exact_cache.get.assert_not_called()

    # on -> off: CacheUpdateStage never writes while on, and CacheCheckStage rejects any
    # entry stamped canonical_adapter_enabled=True even after flag flips off.
    assert await CacheUpdateStage().run(ctx) is None
    exact_cache.put.assert_not_called()

    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", False)
    exact_cache.get.return_value = {
        "response": TEXT,
        "intent": "QUERY",
        "citations": [],
        "route_metadata": {"canonical_adapter_enabled": True},
    }
    monkeypatch.setattr("app.pipeline.stages.cache_stage.hot_cache.get", lambda _k: None)
    assert await CacheCheckStage().run(ctx) is None
    # The stamped entry was read and refused, not skipped by an earlier tier.
    exact_cache.get.assert_called()


def test_compound_delegation_is_blocked_when_canonical_adapter_enabled(monkeypatch):
    p = _pipeline(monkeypatch, flag=True)
    monkeypatch.setattr(settings, "first_person_facet_split_enabled", True)
    monkeypatch.setattr(
        p,
        "_execute_compound",
        Mock(side_effect=AssertionError("compound legacy path must not run")),
    )
    assert (
        p._compound_delegation(
            query="What is stillness and what is suffering?",
            query_dense_vector=[0.1] * 1024,
            query_sparse_vector=None,
            teacher_id="preethaji",
            max_clips=3,
            start_time=0.0,
            cache_bypass=True,
            request_allow_state="none",
            request_block_state="none",
            fp_llm_tokens=[],
            language="en",
            retrieval_query="What is stillness and what is suffering?",
        )
        is None
    )
    result = _run(p)
    assert result.status == "weak_match"


def test_related_clips_reject_missing_canonical_ids_and_keep_valid_ones(monkeypatch):
    from services.first_person_pipeline import _harness_related_clips, _related_clips_for
    from services.tenant_context import TenantContext

    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    monkeypatch.setattr(settings, "first_person_abstain_related_clips_enabled", True)
    base_clip = {
        "point_id": "pt-1",
        "video_id": "abcde123456",
        "start_ms": 5000,
        "end_ms": 9000,
        "verbatim_text": TEXT,
        "transcript_hash": _span().transcript_hash,
        "speaker": "Sri Preethaji",
        "speaker_verified": True,
        "voice_verification_method": "human_listen_v1",
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "first_person_eligible": True,
    }
    incomplete = {
        **base_clip,
        "evidence_id": EVIDENCE_ID,
    }  # missing source_id, tenant_id, corpus_id
    complete = {
        **base_clip,
        "point_id": "pt-2",
        "evidence_id": EVIDENCE_ID,
        "source_id": "fixture-source",
        "tenant_id": TENANT,
        "corpus_id": CORPUS,
    }
    with TenantContext.scope(TENANT, corpus_id=CORPUS):
        assert _related_clips_for([incomplete]) == []
        kept = _related_clips_for([incomplete, complete], tenant_id=TENANT, corpus_id=CORPUS)
        assert len(kept) == 1
        assert kept[0]["source_id"] == "fixture-source"
        assert (kept[0]["tenant_id"], kept[0]["corpus_id"]) == (TENANT, CORPUS)

        harness_kept = _harness_related_clips(
            [(2, incomplete), (3, complete)], tenant_id=TENANT, corpus_id=CORPUS
        )
        assert len(harness_kept) == 1
        assert harness_kept[0]["point_id"] == "pt-2"


@pytest.mark.asyncio
async def test_bridge_and_multipart_enforce_canonical_adapter_end_to_end(monkeypatch):
    from types import SimpleNamespace

    from app.pipeline.stages.first_person_bridge import (
        FirstPersonBridgeStage,
        _serve_question_parts,
    )
    from services.first_person_pipeline import FirstPersonPipelineResult

    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_chat_bridge_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(
        "app.pipeline.stages.first_person_bridge.source_is_authoritatively_licensed",
        lambda **_kw: True,
    )

    active_map = {EVIDENCE_ID: _active()}

    async def _resolve(ids, **kw):
        assert kw["tenant_id"] == TENANT
        assert kw["corpus_id"] == CORPUS
        assert kw["require_explicit_scope"] is True
        return {eid: active_map[eid] for eid in ids if eid in active_map}

    monkeypatch.setattr("services.chat_evidence.resolve_active_candidates", _resolve)
    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _resolve)

    canonical_cit = {
        "evidence_id": EVIDENCE_ID,
        "source_id": "fixture-source",
        "tenant_id": TENANT,
        "corpus_id": CORPUS,
        "source_version": "1",
        "teacher_id": "preethaji",
        "speaker": "Sri Preethaji",
        "speaker_verified": True,
        "voice_verification_method": "human_listen_v1",
        "is_verbatim": True,
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "first_person_eligible": True,
        "verbatim_text": TEXT,
        "text_snippet": TEXT,
        "transcript_hash": _span().source_text_hash,
        "video_id": "abcde123456",
        "start_ms": 5000,
        "end_ms": 9000,
        "start_sec": 5,
        "end_sec": 9,
        "url": "https://www.youtube.com/watch?v=abcde123456",
        "source_url": "https://www.youtube.com/watch?v=abcde123456",
    }
    incomplete_cit = {k: v for k, v in canonical_cit.items() if k != "source_id"}

    embedding = SimpleNamespace(
        encode_single_full_async=AsyncMock(return_value={"dense": [0.1] * 1024, "sparse": {}})
    )
    container = SimpleNamespace(
        embedding=embedding,
        serene_mind=None,
        guardrails=SimpleNamespace(check_output=AsyncMock(return_value={"blocked": False})),
    )

    # 1. Multipart drops citation missing source_id
    bad_pipe = SimpleNamespace(
        execute=lambda **_kw: FirstPersonPipelineResult(
            answer_text=TEXT,
            citations=[incomplete_cit],
            status="success",
            is_direct_answer=True,
            latency_ms=1.0,
        )
    )
    from services.tenant_context import TenantContext

    with TenantContext.scope(TENANT, corpus_id=CORPUS):
        assert (
            await _serve_question_parts(
                container,
                bad_pipe,
                ["part one", "part two"],
                "part one and part two",
                tenant_id=TENANT,
                corpus_id=CORPUS,
            )
            is None
        )

        # 2. Multipart serves valid canonical citation
        good_pipe = SimpleNamespace(
            execute=lambda **_kw: FirstPersonPipelineResult(
                answer_text=TEXT,
                citations=[canonical_cit],
                status="success",
                is_direct_answer=True,
                latency_ms=1.0,
            )
        )
        ok_parts = await _serve_question_parts(
            container,
            good_pipe,
            ["part one", "part two"],
            "part one and part two",
            tenant_id=TENANT,
            corpus_id=CORPUS,
        )
        assert ok_parts is not None
        assert ok_parts[0].citations[0]["source_id"] == "fixture-source"

    # 3. FirstPersonBridgeStage.run end-to-end: delivers valid canonical, abstains on missing/withdrawn
    monkeypatch.setattr(
        "app.pipeline.stages.first_person_bridge._fp_pipeline", lambda _c: good_pipe
    )
    ctx = SimpleNamespace(
        container=container,
        user_msg="What does stillness reveal?",
        preferred_lang="en",
        language="en",
        user={"id": "u1", "tenant_id": TENANT, "corpus_id": CORPUS},
        assistant_scope=None,
        assistant_authorized=True,
        cache_bypass=True,
        incognito=False,
        state={},
        assessment=None,
        trace_id="tr-1",
        start_time=0.0,
        route_metadata={},
        routing_chain=[],
    )
    res = await FirstPersonBridgeStage().run(ctx)
    assert res is not None
    assert res.route_decision == "first_person_bridge"
    assert res.final_answer == TEXT
    assert res.citations[0]["source_id"] == "fixture-source"

    # Withdrawn -> abstains
    active_map.clear()
    withdrawn_res = await FirstPersonBridgeStage().run(ctx)
    assert withdrawn_res is not None
    assert withdrawn_res.route_decision == "first_person_abstain"
    assert withdrawn_res.citations == []
