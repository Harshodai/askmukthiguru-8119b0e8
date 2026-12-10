"""Task 2 — FirstPersonBridgeStage (app/pipeline/stages/first_person_bridge.py).

Covers the nine explicit sub-tasks of the plan
(`.claude/tasks/world_class_production_elevation_and_docker_redeploy.md` §Task 2):

  1. Eligibility exclusion — only first_person_v7 clip citations can render
     teacher voice; chat-corpus / OKF entries never do.
  2. Verbatim-only assembly — the served answer is the pipeline's own
     assertion-gated text, byte-for-byte; no generation in the stage.
  3. Citation contract — covered in tests/test_citation_contract.py.
  4. `_unquote_unverifiable_spans` interaction — the bridge returns before
     GraphStage, and clip text is present in the guard's context anyway.
  5. Translation policy — quotes never translated; glue only, fail-open.
  6. Safety ordering — after InputGuardrailStage + DistressStage.
  7. Cache contract — returns before CacheUpdateStage; cache keys are
     language-scoped.
  8. Degradation — exception / kill-switch-off => today's graph path.
  9. Release gate — validate_first_person_production_contract() still passes.

Everything runs against a mocked FirstPersonPipeline: no Qdrant, no Neo4j,
no LLM calls.
"""

from __future__ import annotations

import inspect
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.orchestrator_utils import _TRANSLATION_CACHE, cache_language_key
from app.pipeline.pipeline_coordinator import PipelineCoordinator
from app.pipeline.result import PipelineResult
from app.pipeline.stages import build_default_pipeline
from app.pipeline.stages import first_person_bridge as bridge_module
from app.pipeline.stages.context import PipelineContext
from app.pipeline.stages.first_person_bridge import FirstPersonBridgeStage
from app.pipeline.stages.stage_runner import StageRunner
from services.serene_mind_engine import DistressLevel

_CLIP_TEXT = (
    "Suffering is resistance to what is, and the body holds every resistance "
    "it has ever met until you meet it with awareness."
)

# Invariant 1 (answer text is evidence): the served body is the verbatim quote
# plus its attribution — the "related clips" pointer, the section heading and the
# reflection questions ride route metadata, never the body.
_ANSWER = _CLIP_TEXT
_RELATED_HEADING = "Related, not a direct answer"
_REFLECTION_QUESTIONS = (
    "*Where does resistance show up in the body right now?*\n\n"
    "*What remains when you stop fighting what is here?*"
)

# The exact stage-name chain with the FP bridge kill-switch off.
# (W4 2026-10-11: OffTopicStage inserted after distress_detection; the
# "before Task 2" snapshot above is otherwise unchanged.)
_PRE_BRIDGE_CHAIN = [
    "kill_switch",
    "cache_check",
    "request_state",
    "input_guardrails",
    "distress_detection",
    "circuit_breaker",
    "doctrine_cache",
    "casual_short_circuit",
    "off_topic_short_circuit",
    "bounded_comparison_short_circuit",
    # T-B14 backend half: PersonalizeStage gates the explicit personalize
    # opt-in after the safety lane, before the graph.
    "personalize",
    "langgraph",
    "meditation_gen",
    "translation",
    "tone_adapter",
    "output_guardrails",
    "memory_save",
    "cache_update",
    "result_assembly",
]


def _clip_citation(**overrides) -> dict:
    """FirstPersonPipeline._build_citation shape (sub-task 3 fixture)."""
    citation = {
        "point_id": "abc123@99s",
        "video_id": "abc123",
        "start_ms": 99_000,
        "end_ms": 129_000,
        "timestamp_seconds": 99,
        "speaker": "Sri Preethaji",
        "teacher_id": "preethaji",
        "transcript_hash": "0" * 64,
        "verbatim_text": _CLIP_TEXT,
        "text_snippet": _CLIP_TEXT,
        "source_url": "https://www.youtube.com/watch?v=abc123&t=99s",
        "video_url": "https://www.youtube.com/watch?v=abc123",
        "playback_start_seconds": 98.5,
        "playback_end_seconds": 129.5,
        "playback_url": "https://www.youtube.com/watch?v=abc123&t=98s",
        "confidence": 0.71,
        "is_verbatim": True,
        "first_person_eligible": True,
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "provenance_kind": "speech_turn_clip",
        "caption_status": "auto_transcript",
    }
    citation.update(overrides)
    if "transcript_hash" not in overrides and "source_text_hash" not in overrides:
        # NEW-SEC-1: the bridge re-checks sha256(verbatim_text) at assembly, as
        # the store's integrity gate does; a fixture clip carries its real hash.
        import hashlib

        citation["transcript_hash"] = hashlib.sha256(
            str(citation["verbatim_text"]).encode("utf-8")
        ).hexdigest()
    return citation


def _fp_result(
    *,
    answer: str = _ANSWER,
    citations: list | None = None,
    status: str = "success",
    is_direct: bool = True,
    related_clips_heading: str | None = None,
    atma_vichara_inquiry: str | None = None,
    editorial_set: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        answer_text=answer,
        citations=[_clip_citation()] if citations is None else citations,
        status=status,
        is_direct_answer=is_direct,
        latency_ms=42.0,
        cached=False,
        error=None,
        related_clips_heading=related_clips_heading,
        atma_vichara_inquiry=atma_vichara_inquiry,
        editorial_set=editorial_set,
    )


def _container(*, block_output: bool = False) -> MagicMock:
    container = MagicMock()
    container.guardrails = AsyncMock()
    container.guardrails.check_output.return_value = {
        "blocked": block_output,
        "reason": "phrase" if block_output else None,
    }
    container.embedding = AsyncMock()
    container.embedding.encode_single_full_async.return_value = {
        "dense": [0.0] * int(settings.embedding_dimension),
        "sparse": {},
    }
    container.serene_mind = None
    container.translation = None
    return container


def _ctx(
    container,
    *,
    msg: str = "What is suffering?",
    lang: str = "en",
    is_indic: bool = False,
) -> PipelineContext:
    return PipelineContext(
        container=container,
        coordinator=MagicMock(),
        request=MagicMock(),
        user_msg=msg,
        preferred_lang=lang,
        is_indic=is_indic,
        trace_id="trace-bridge-test",
        start_time=time.time(),
        state={"user_msg_en": msg},
    )


@pytest.fixture(autouse=True)
def _bridge_gates(monkeypatch):
    """The stage's own gates on, and a clean glue-translation cache."""
    monkeypatch.setattr(settings, "first_person_chat_bridge_enabled", True)
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    # Most bridge tests exercise the explicit first-person-only rollback path;
    # production default behavior is pinned separately below.
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(
        bridge_module,
        "source_is_authoritatively_licensed",
        lambda **kwargs: kwargs.get("domain_rights_status") == "licensed",
    )
    _TRANSLATION_CACHE.clear()


@pytest.fixture
def fp_pipeline(monkeypatch):
    """Patch the stage's pipeline lookup with a mocked FirstPersonPipeline."""
    pipeline = MagicMock()
    pipeline.execute = MagicMock(return_value=_fp_result())
    monkeypatch.setattr(bridge_module, "_fp_pipeline", lambda container: pipeline)
    return pipeline


# ---------------------------------------------------------------------------
# Sub-task 1 — eligibility exclusion (voice-verified teacher voice only)
# ---------------------------------------------------------------------------


def test_stage_documents_the_chat_corpus_exclusion_rule():
    """The chat-corpus / OKF exclusion must be stated where it is enforced."""
    source = inspect.getsource(bridge_module)
    assert "spiritual_wisdom_contextual" in source
    assert "OKF summaries may NEVER render as teacher speech" in source


@pytest.mark.asyncio
async def test_mixed_clip_and_non_clip_citations_abstain_all_or_nothing(fp_pipeline):
    """Dropping any source cannot leave its quote in an uncited answer body."""
    chat_chunk = {
        "source_url": "https://example.com/chunk-1",
        "text_snippet": "machine rewritten corpus text",
        "speaker": "Sri Krishnaji",
    }
    okf_entry = {
        "source_url": "https://example.com/okf-1",
        "text_snippet": "curated doctrine summary",
        "provenance_kind": "curated_okf",
    }
    fp_pipeline.execute.return_value = _fp_result(
        citations=[chat_chunk, okf_entry, _clip_citation()]
    )

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.citations == []
    assert _CLIP_TEXT not in result.final_answer


@pytest.mark.asyncio
async def test_answer_with_only_chat_or_okf_citations_is_not_served(fp_pipeline):
    fp_pipeline.execute.return_value = _fp_result(
        citations=[
            {"source_url": "https://example.com/chunk-1", "text_snippet": "rewritten"},
            {"source_url": "https://example.com/okf-1", "text_snippet": "doctrine"},
        ]
    )

    # First-person-only default: ineligible citations abstain, never fall through.
    result = await FirstPersonBridgeStage().run(_ctx(_container()))
    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert "rewritten" not in result.final_answer


@pytest.mark.parametrize("domain_rights_status", [None, "unverified", "revoked"])
@pytest.mark.asyncio
async def test_nonlicensed_or_missing_canonical_rights_abstains_all_or_nothing(
    fp_pipeline, domain_rights_status
):
    citation = _clip_citation()
    if domain_rights_status is None:
        citation.pop("domain_rights_status")
    else:
        citation["domain_rights_status"] = domain_rights_status
    fp_pipeline.execute.return_value = _fp_result(citations=[citation])

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.citations == []
    assert _CLIP_TEXT not in result.final_answer


# ---------------------------------------------------------------------------
# Sub-task 2 — verbatim-only assembly (zero generation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assembled_answer_is_source_verbatim_only(fp_pipeline):
    """The bridge removes renderer prose and serves only cited source words."""
    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.final_answer == _ANSWER
    assert _CLIP_TEXT in result.final_answer
    assert result.model_used is None
    assert result.model_provider is None
    assert result.verification["method"] == "first_person_verbatim_clip_gate"
    assert result.verification["passed"] is True
    assert result.verification["citation_integrity_verified"] is True
    assert result.verification["evidence_set_supported"] is True
    assert result.citations_verified is True
    assert result.faithfulness_score is None  # not computed — never fabricated


@pytest.mark.asyncio
async def test_editorial_set_verification_is_bounded_and_survives_chat_serialization(fp_pipeline):
    fp_pipeline.execute.return_value = _fp_result(
        editorial_set={
            "status": "partial",
            "primary_intent": "definition",
            "candidate_facets": ["experience", "connection", "not_a_real_facet"],
            "teacher_scope": "both",
            "facet_coverage": {
                "definition": "direct",
                "experience": "absent",
                "not_a_real_facet": "direct",
            },
            "candidate_contexts": 99,
            "selected_contexts": 99,
            "query": "private query must not be projected",
            "source_span_ids": ["private-source-id"],
        }
    )

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    summary = result.verification["editorial_set"]
    assert summary == {
        "status": "partial",
        "primary_intent": "definition",
        "candidate_facets": ["experience", "connection"],
        "teacher_scope": None,
        "facet_coverage": {"definition": "direct", "experience": "absent"},
        "candidate_contexts": 8,
        "selected_contexts": 5,
        "planner_version": "first_person_facets_v1",
        "selector_version": "first_person_set_selector_v3",
    }
    assert "query" not in summary
    assert "source_span_ids" not in summary
    assert result.verification["passed"] is False
    assert result.verification["citation_integrity_verified"] is True
    assert result.verification["evidence_set_supported"] is False
    assert result.to_chat_response()["verification"]["editorial_set"] == summary


def test_stage_contains_no_text_generation_call():
    """No LLM generate/weave call exists in the bridge (selection-only)."""
    source = inspect.getsource(bridge_module)
    assert ".generate(" not in source
    assert ".weave(" not in source


@pytest.mark.asyncio
async def test_answer_without_its_clip_text_is_refused(fp_pipeline):
    """A paraphrased answer must never be served as teacher speech."""
    fp_pipeline.execute.return_value = _fp_result(
        answer="Sri Preethaji teaches that awareness dissolves all inner conflict."
    )

    # First-person-only default: refusal abstains, never falls through.
    result = await FirstPersonBridgeStage().run(_ctx(_container()))
    assert result is not None
    assert result.route_decision == "first_person_abstain"


def test_quote_weaver_gate_rejects_a_paraphrased_quote():
    """The gate the bridge inherits: quoted text must be an exact substring."""
    from services.quote_weaver import QuoteWeaverAssertionGate

    quoted_exact = (
        f'Listen: "{_CLIP_TEXT}"\n\n'
        "https://www.youtube.com/watch?v=abc123&t=99s\n\n"
        "---\n\n"
        "*What are you resisting?*\n"
    )
    quoted_paraphrase = quoted_exact.replace(
        _CLIP_TEXT, "suffering is basically just resistance, you know"
    )

    clips = [{"video_id": "abc123", "verbatim_text": _CLIP_TEXT}]
    valid, _reason = QuoteWeaverAssertionGate.validate(quoted_exact, clips, [])
    assert valid is True

    valid, reason = QuoteWeaverAssertionGate.validate(quoted_paraphrase, clips, [])
    assert valid is False
    assert "quote" in str(reason).lower()


# ---------------------------------------------------------------------------
# Sub-task 4 — _unquote_unverifiable_spans interaction
# ---------------------------------------------------------------------------


def test_bridge_returns_before_the_graph_quote_stripper():
    names = [s.name for s in build_default_pipeline()]
    # Plug-and-play cutover: the bridge is no longer a chain stage — it runs
    # inside the graph as the registry-dispatched first_person module and
    # routes to END before format_final_answer (_route_after_first_person).
    assert "first_person_bridge" not in names
    source = inspect.getsource(bridge_module)
    # The stage never invokes the graph's quote stripper itself.
    assert "_unquote_unverifiable_spans(" not in source


@pytest.mark.asyncio
async def test_clip_text_is_present_in_the_context_the_quote_guard_checks(fp_pipeline):
    """If any cleaning chain did run, the clip text it checks against is there.

    The guard demotes quotes absent from its docs list; bridged citations
    carry the verbatim text, so the served quote verifies against them.
    """
    from rag.nodes.generation import _unquote_unverifiable_spans

    result = await FirstPersonBridgeStage().run(_ctx(_container()))
    assert result is not None

    quoted_answer = f'The teaching is plain: "{_CLIP_TEXT}"'
    guard_docs = [{"text": c["verbatim_text"]} for c in result.citations]
    kept, removed = _unquote_unverifiable_spans(quoted_answer, guard_docs)
    assert removed == 0
    assert _CLIP_TEXT in kept

    # With an unrelated docs list the same guard would strip it — which is
    # exactly why the bridge returns before the graph's cleaning chain (an
    # empty docs list is a documented no-op for this helper).
    _kept, removed_without_docs = _unquote_unverifiable_spans(
        quoted_answer, [{"text": "an unrelated corpus passage about other things"}]
    )
    assert removed_without_docs == 1


# ---------------------------------------------------------------------------
# Sub-task 5 — translation policy (quotes never translated)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hindi_preferring_user_gets_verbatim_quotes_and_localized_glue(fp_pipeline):
    container = _container()
    seen: list[str] = []

    async def _translate(*, text: str, source_lang: str, target_lang: str, **_kw):
        seen.append(text)
        assert source_lang == "en"
        assert target_lang == "hi"
        return f"HI({text})"

    container.translation = MagicMock()
    container.translation.translate_text = _translate

    result = await FirstPersonBridgeStage().run(_ctx(container, lang="hi", is_indic=True))

    assert result is not None
    # Quotes: verbatim, untranslated English teacher words.
    assert _CLIP_TEXT in result.final_answer
    assert f"HI({_CLIP_TEXT})" not in result.final_answer
    # Invariant 1: the served body is evidence only, so there is no platform
    # glue inside it to translate — the translator is never handed the teacher's
    # words, their link or their attribution line.
    for fragment in seen:
        assert _CLIP_TEXT not in fragment
        assert "https://www.youtube.com" not in fragment
        assert "**Sri Preethaji**" not in fragment
    # The clip text still appears exactly once — never split by translation.
    assert result.final_answer.count(_CLIP_TEXT) == 1


@pytest.mark.asyncio
async def test_glue_translation_timeout_fails_open_with_quotes_intact(fp_pipeline):
    container = _container()

    async def _timeout(*, text: str, source_lang: str, target_lang: str, **_kw):
        raise TimeoutError("translation budget exhausted")

    container.translation = MagicMock()
    container.translation.translate_text = _timeout

    result = await FirstPersonBridgeStage().run(_ctx(container, lang="hi", is_indic=True))

    assert result is not None
    assert result.final_answer == _CLIP_TEXT
    assert result.citations[0]["speaker"] == "Sri Preethaji"
    assert result.citations[0]["is_verbatim"] is True
    assert result.citations[0]["rights_cleared"] is True


@pytest.mark.asyncio
async def test_english_preferring_user_never_triggers_translation(fp_pipeline):
    container = _container()
    container.translation = MagicMock()
    container.translation.translate_text = AsyncMock()

    result = await FirstPersonBridgeStage().run(_ctx(container, lang="en", is_indic=False))

    assert result is not None
    container.translation.translate_text.assert_not_called()


# ---------------------------------------------------------------------------
# Sub-task 6 — safety ordering (bridge after guardrails + distress)
# ---------------------------------------------------------------------------


def test_bridge_is_ordered_after_input_guardrail_and_distress():
    names = [s.name for s in build_default_pipeline()]
    assert names.index("input_guardrails") < names.index("distress_detection")
    assert names.index("distress_detection") < names.index("langgraph")
    # Cutover: first-person runs INSIDE the langgraph stage (registry module),
    # reached only after the whole outer safety lane — no chain entry of its own.
    assert "first_person_bridge" not in names


@pytest.mark.asyncio
async def test_acute_self_harm_query_never_reaches_the_bridge(monkeypatch):
    """DISTRESS preempts: zero citations, bridge never invoked, no graph run."""
    from app.pipeline.stages.distress_stage import DistressStage
    from services.serene_mind_engine import DistressAssessment, DistressLevel

    distress = DistressStage()
    distress._detect_distress = AsyncMock(
        return_value=DistressAssessment(
            level=DistressLevel.CRISIS,
            confidence=0.99,
            detected_signals=["suicide"],
            recommended_response_type="crisis",
        )
    )
    distress._maybe_trigger_proactive_serene_mind = AsyncMock()

    bridge_ran = AsyncMock(return_value=None)
    monkeypatch.setattr(FirstPersonBridgeStage, "_bridge", bridge_ran)

    called: list[str] = []

    class _Sentinel:
        name = "langgraph"

        async def run(self, _ctx):
            called.append("graph")
            return None

    ctx = SimpleNamespace(
        state={"user_msg_en": "I want to kill myself tonight", "distress_history": []},
        user_msg="I want to kill myself tonight",
        preferred_lang="en",
        trace_id="trace-distress",
        start_time=time.time(),
        routing_chain=[],
        route_metadata={},
    )

    result = await StageRunner.run(
        [distress, FirstPersonBridgeStage(), _Sentinel()], ctx, coordinator=None
    )

    assert result is not None
    assert result.intent == "DISTRESS"
    assert result.citations == []
    assert result.route_decision == "crisis_preempted"
    bridge_ran.assert_not_awaited()
    assert called == []  # graph never ran either


# ---------------------------------------------------------------------------
# Sub-task 7 — cache contract
# ---------------------------------------------------------------------------


def test_bridge_returns_before_cache_update():
    import importlib

    names = [s.name for s in build_default_pipeline()]
    # Cutover: the bridge is in-graph; its PipelineResult short-circuits the
    # chain at GraphStage, so cache_update still never runs for FP answers.
    assert "first_person_bridge" not in names
    graph_stage_src = inspect.getsource(importlib.import_module("app.pipeline.stages.graph_stage"))
    assert "isinstance(result, PipelineResult)" in graph_stage_src


@pytest.mark.asyncio
async def test_stage_runner_stops_at_the_bridge_so_cache_update_never_runs(fp_pipeline):
    from app.pipeline.stages.base import Stage

    ran: list[str] = []

    class _Recorder(Stage):
        name = "cache_update"

        async def run(self, _ctx):
            ran.append("cache_update")
            return None

    result = await StageRunner.run(
        [FirstPersonBridgeStage(), _Recorder()], _ctx(_container()), coordinator=None
    )

    assert result is not None
    assert result.route_decision == "first_person_bridge"
    assert ran == []  # bridge results are never written to the shared cache


def test_cache_key_is_language_scoped():
    """A bridge answer must never be replayed under another language's key."""
    fake_self = SimpleNamespace(_is_standalone_question=lambda _msg: True)
    message = "what is inner peace"
    key_en = PipelineCoordinator._build_context_aware_cache_key(fake_self, message, "en")
    key_hi = PipelineCoordinator._build_context_aware_cache_key(fake_self, message, "hi")

    assert key_en != key_hi
    assert cache_language_key(message, "en") in key_en
    assert cache_language_key(message, "hi") in key_hi


def test_cache_check_lookups_are_language_prefixed():
    """CacheCheckStage's own semantic key carries the preferred language."""
    from app.pipeline.stages import cache_stage

    source = " ".join(inspect.getsource(cache_stage.CacheCheckStage).split())
    assert "preferred_lang or 'en'" in source


# ---------------------------------------------------------------------------
# Sub-task 8 — failure / degradation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bridge_exception_falls_through_to_graph(monkeypatch):
    # Fallback-ON branch: an exception lets GraphStage run exactly as before.
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)

    def _boom(_container):
        raise RuntimeError("calibration profile missing")

    monkeypatch.setattr(bridge_module, "_fp_pipeline", _boom)

    called: list[str] = []

    class _Sentinel:
        name = "langgraph"

        async def run(self, _ctx):
            called.append("graph")
            return PipelineResult(final_answer="graph answer", route_decision="query")

    result = await StageRunner.run(
        [FirstPersonBridgeStage(), _Sentinel()], _ctx(_container()), coordinator=None
    )

    assert called == ["graph"]
    assert result is not None
    assert result.final_answer == "graph answer"


@pytest.mark.asyncio
async def test_embedding_failure_falls_through_to_graph(monkeypatch):
    # Fallback-ON branch (default is first-person-only abstain).
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    container = _container()
    container.embedding.encode_single_full_async = AsyncMock(side_effect=RuntimeError("down"))

    assert await FirstPersonBridgeStage().run(_ctx(container)) is None


@pytest.mark.parametrize(
    ("status", "is_direct"),
    [
        ("abstained", False),
        ("weak_match", False),
        ("error", False),
        ("crisis_redirect", False),
        ("success", False),  # below the calibrated profile threshold
    ],
)
@pytest.mark.asyncio
async def test_non_direct_outcomes_fall_through_to_graph(
    fp_pipeline, status, is_direct, monkeypatch
):
    # Fallback-ON branch (default is first-person-only abstain; weak_match
    # additionally needs the opt-out off to isolate the fall-through).
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    monkeypatch.setattr(settings, "first_person_serve_weak_match", False)
    fp_pipeline.execute.return_value = _fp_result(status=status, is_direct=is_direct)

    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None


@pytest.mark.asyncio
async def test_output_rail_block_falls_through_to_graph(fp_pipeline, monkeypatch):
    """Decision: a blocked bridge answer is never served — GraphStage runs."""
    # Fallback-ON branch (default is first-person-only abstain).
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    assert await FirstPersonBridgeStage().run(_ctx(_container(block_output=True))) is None


@pytest.mark.asyncio
async def test_kill_switch_off_restores_exact_current_behavior(monkeypatch, fp_pipeline):
    monkeypatch.setattr(settings, "first_person_chat_bridge_enabled", False)

    # The stage is not even constructed...
    names = [s.name for s in build_default_pipeline()]
    assert "first_person_bridge" not in names
    assert names == _PRE_BRIDGE_CHAIN
    # ...and a directly-constructed stage does nothing either.
    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_route_flag_off_means_no_bridge(monkeypatch, fp_pipeline):
    """The bridge never becomes a second, ungated first-person path."""
    monkeypatch.setattr(settings, "first_person_route_enabled", False)

    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None
    fp_pipeline.execute.assert_not_called()


# ---------------------------------------------------------------------------
# Ask-1 — FP-primary: general LLM fallback switch (first_person_llm_fallback_enabled)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_off_weak_match_abstains_instead_of_generating(fp_pipeline, monkeypatch):
    """Owner switch: no verbatim match + LLM fallback off => honest static
    abstain, never a fall-through to the generating graph."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "first_person_serve_weak_match", False)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.citations == []
    assert result.model_used is None
    assert result.model_provider is None
    assert result.verification["method"] == "first_person_no_match_abstain"
    assert "verified verbatim teaching" in result.final_answer
    assert result.route_metadata["llm_fallback_enabled"] is False
    assert result.route_metadata["decline_status"] == "weak_match"


@pytest.mark.parametrize("status", ["abstained", "success"])  # success = below threshold
@pytest.mark.asyncio
async def test_fallback_off_other_declines_also_abstain(fp_pipeline, monkeypatch, status):
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(status=status, is_direct=False)

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"


@pytest.mark.asyncio
async def test_fallback_off_store_error_gets_unavailable_message(fp_pipeline, monkeypatch):
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(status="error", is_direct=False)

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.verification["method"] == "first_person_store_unavailable"
    assert "teaching library" in result.final_answer


@pytest.mark.asyncio
async def test_crisis_redirect_always_falls_through_even_with_fallback_off(
    fp_pipeline, monkeypatch
):
    """Safety carve-out: crisis must keep flowing to distress handling."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(status="crisis_redirect", is_direct=False)

    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None


@pytest.mark.asyncio
async def test_imperative_meditation_falls_through_with_fallback_off(fp_pipeline, monkeypatch):
    """Product carve-out: the graph's meditation guide stays reachable."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(status="abstained", is_direct=False)

    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg="Start the meditation"))

    assert result is None


@pytest.mark.asyncio
async def test_fallback_off_does_not_affect_a_direct_serve(fp_pipeline, monkeypatch):
    """FP-primary: a verbatim serve is unaffected by the fallback switch."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_bridge"
    assert _CLIP_TEXT in result.final_answer


def test_fallback_flag_defaults_to_off_and_is_declared():
    """Owner decision 2026-10-23: first-person-only chat, so the LLM fallback defaults off."""
    from app.config import Settings

    assert "first_person_llm_fallback_enabled" in Settings.model_fields
    assert Settings.model_fields["first_person_llm_fallback_enabled"].default is False


# ---------------------------------------------------------------------------
# Sub-task 9 — release gate
# ---------------------------------------------------------------------------


def test_release_gate_still_passes_and_is_still_called_at_boot():
    from app.release_manifest import get_release_manifest
    from services.first_person_release import validate_first_person_production_contract

    # Dev/test config must pass (the gate only hardens in production).
    validate_first_person_production_contract(settings, get_release_manifest())

    main_source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    assert "validate_first_person_production_contract(" in main_source
    # The posture log names the bridge + route flags so the deploy log proves
    # which serving path was live (review 2026-10-14). The flag is still not
    # part of the release contract: killing the bridge cannot make an
    # otherwise-safe first-person release unsafe.
    assert "first_person_chat_bridge_enabled" in main_source
    assert "first_person_route_enabled" in main_source


@pytest.mark.asyncio
async def test_bridge_dispatches_memory_persistence(monkeypatch, fp_pipeline):
    """Verify that when first-person answers, non-blocking memory write is dispatched."""
    import asyncio

    monkeypatch.setattr(settings, "memory_write", True)
    mock_canonical = MagicMock()
    mock_canonical.post_response_memory = AsyncMock()

    mock_outbox = MagicMock()
    mock_outbox.active_consent = AsyncMock(return_value={"id": "consent_123"})

    container = _container()
    container.canonical_memory_integration = mock_canonical
    container.memory_outbox = mock_outbox

    valid_user_id = "a1b2c3d4-e5f6-7a8b-9c0d-1e2f3a4b5c6d"
    context = _ctx(container)
    context.user_id = valid_user_id  # Authenticated persistable user
    context.incognito = False

    result = await FirstPersonBridgeStage().run(context)
    assert result is not None
    assert result.route_decision == "first_person_bridge"

    # Give the background task a moment to execute on the event loop
    await asyncio.sleep(0.05)
    mock_canonical.post_response_memory.assert_called_once()
    call_kwargs = mock_canonical.post_response_memory.call_args.kwargs
    assert call_kwargs["user_id"] == valid_user_id
    assert _CLIP_TEXT in call_kwargs["response"]


@pytest.mark.asyncio
async def test_bridge_resolves_conversational_followup(fp_pipeline):
    """Verify that conversational follow-up queries expand with prior chat history context."""
    container = _container()
    context = _ctx(container, msg="How do I practice it?")
    context.chat_body_messages = [
        {"role": "user", "content": "What is the Beautiful State?"},
        {
            "role": "assistant",
            "content": "The Beautiful State is an inner state of peace and connection.",
        },
    ]

    result = await FirstPersonBridgeStage().run(context)
    assert result is not None
    # Embedding was called with expanded context
    call_args = container.embedding.encode_single_full_async.call_args[0]
    assert "What is the Beautiful State?" in call_args[0]
    assert "How do I practice it?" in call_args[0]


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v"]))


# ---------------------------------------------------------------------------
# Grief / distress — the compassionate path, never a topic-matched clip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [DistressLevel.MODERATE, DistressLevel.SEVERE])
async def test_distressed_seeker_is_not_served_a_clip(fp_pipeline, monkeypatch, level):
    """Live 2026-10-05: "my mother died" was served a suffering-state clip.

    MODERATE is now the owner-ruled *additive* case and is flag-gated (2026-10-19), so pin
    the flag OFF here; the flag-ON behaviour has its own block below. SEVERE and CRISIS
    decline completely at every flag value.
    """
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", False)
    ctx = _ctx(_container(), msg="my mother died last week and I cannot stop crying")
    ctx.assessment = SimpleNamespace(level=level)

    assert await FirstPersonBridgeStage().run(ctx) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [DistressLevel.NONE, DistressLevel.MILD])
async def test_mild_or_no_distress_still_gets_the_clip(fp_pipeline, level):
    ctx = _ctx(_container())
    ctx.assessment = SimpleNamespace(level=level)

    result = await FirstPersonBridgeStage().run(ctx)
    assert result is not None and result.final_answer == _ANSWER


def test_decline_level_matches_distress_moderate():
    assert bridge_module._DISTRESS_DECLINE_LEVEL == DistressLevel.MODERATE.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "msg",
    [
        "How do I practice Soul Sync?",
        "guide me through the serene mind meditation",
        "What are the steps of soul sync",
    ],
)
async def test_guided_practice_requests_go_to_the_graph(fp_pipeline, msg, monkeypatch):
    # Fallback-ON carve-out branch (first-person-only default serves a clip or abstains).
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    assert await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg)) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_question_about_a_practice_still_gets_a_clip(fp_pipeline):
    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg="What is Soul Sync?"))
    assert result is not None


# ---------------------------------------------------------------------------
# Question shape — one verbatim clip cannot answer a contrast, a root cause, a
# personal how-to or a multi-part question (Manus audit 2026-10-05).
# ---------------------------------------------------------------------------

_AUDIT_SCENARIOS = [
    "What is the root cause of human suffering, and how do two states of being "
    "determine our daily life?",
    "How can I heal from self-judgment and the inner wall of defense in my relationships?",
    "Guide me in a meditation to calm the wandering mind and experience inner stillness.",
    "How does the wisdom of Ekam view the difference between detachment and living "
    "in a beautiful state?",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("msg", _AUDIT_SCENARIOS)
async def test_audit_scenarios_decline_the_bridge(fp_pipeline, msg, monkeypatch):
    # Fallback-ON branch (first-person-only default serves a clip with the
    # safety boundary or abstains instead of handing to the graph).
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    assert await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg)) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "msg",
    [
        "What is the difference between pleasure and the beautiful state?",
        "Detachment vs presence",
        "Compare Soul Sync and Serene Mind",
        "Why do I keep suffering?",
        "What causes anger?",
        "How do I stop overthinking?",
        "How to let go of the past",
        "What is the Beautiful State? How do I live in it?",
        "Should I forgive my mother?",
    ],
)
async def test_synthesis_shaped_questions_decline_the_bridge(fp_pipeline, msg, monkeypatch):
    # Fallback-ON branch (first-person-only default serves a clip with the
    # safety boundary or abstains instead of handing to the graph).
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    assert await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg)) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_refusal_paths_fall_through_with_fallback_on(fp_pipeline, monkeypatch):
    """Review P3-6: the fallback-ON leg of both refusal paths still hands to the graph."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        citations=[
            {"source_url": "https://example.com/chunk-1", "text_snippet": "rewritten"},
        ]
    )
    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None
    fp_pipeline.execute.return_value = _fp_result(
        answer="Sri Preethaji teaches that awareness dissolves all inner conflict."
    )
    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None


@pytest.mark.asyncio
async def test_synthesis_question_abstains_when_fallback_is_explicitly_off(
    fp_pipeline, monkeypatch
):
    """The opt-out preserves first-person-only abstention when specifically configured."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(status="abstained", is_direct=False)
    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg="Why do I keep suffering?"))
    assert result is not None
    assert result.route_decision == "first_person_abstain"
    fp_pipeline.execute.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "msg",
    [
        "What is the Beautiful State?",
        "What is Soul Sync?",
        "What does Sri Krishnaji say about anger?",
        "Why did you build Ekam?",
    ],
)
async def test_plain_what_is_questions_still_reach_the_clip(fp_pipeline, msg):
    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg))
    assert result is not None and result.final_answer == _ANSWER
    fp_pipeline.execute.assert_called_once()


# ---------------------------------------------------------------------------
# First-person-only chat (owner decision 2026-10-11): weak_match opt-in + boundaries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_weak_match_is_declined_by_default(fp_pipeline, monkeypatch):
    monkeypatch.setattr(settings, "first_person_serve_weak_match", False)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)

    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None  # graph runs


@pytest.mark.asyncio
async def test_weak_match_is_served_labelled_when_owner_opts_in(fp_pipeline, monkeypatch):
    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "relationship_safety_boundary_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        answer=f"**Sri Preethaji**\n\n{_CLIP_TEXT}",
        status="weak_match",
        is_direct=False,
        related_clips_heading=_RELATED_HEADING,
    )

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    # Invariant 1: the "Related, not a direct answer" heading is a UI affordance
    # carried in metadata, never prepended to the verbatim quote.
    assert "Related, not a direct answer" not in result.final_answer
    assert result.route_metadata["related_clips_heading"] == _RELATED_HEADING
    assert _CLIP_TEXT in result.final_answer
    assert result.model_used is None
    assert result.verification["direct"] is False
    assert result.route_decision == "first_person_bridge"


@pytest.mark.asyncio
async def test_first_person_only_relationship_question_gets_clip_plus_safety_boundary(
    fp_pipeline, monkeypatch
):
    from guardrails.lightweight_handler import RELATIONSHIP_SAFETY_BOUNDARY

    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "relationship_safety_boundary_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)
    msg = "How can I heal from self-judgment and the wall of defense in my relationships?"

    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg))

    assert result is not None  # not handed to the generating graph
    assert _CLIP_TEXT in result.final_answer
    # Invariant 1: the boundary is platform copy, delivered beside the clip.
    assert RELATIONSHIP_SAFETY_BOUNDARY not in result.final_answer
    assert RELATIONSHIP_SAFETY_BOUNDARY in result.route_metadata["safety_notices"]


@pytest.mark.asyncio
async def test_relationship_question_still_goes_to_graph_when_llm_fallback_on(
    fp_pipeline, monkeypatch
):
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    msg = "How can I heal from self-judgment and the wall of defense in my relationships?"

    assert await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg)) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_weak_match_with_llm_fallback_passes_related_clips_and_yields_to_graph(
    fp_pipeline, monkeypatch
):
    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    # Related clips reach graph state only with grounded synthesis on (both default off).
    monkeypatch.setattr(settings, "first_person_grounded_synthesis_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        answer=f"**Sri Preethaji**\n\n{_CLIP_TEXT}",
        status="weak_match",
        is_direct=False,
    )
    context = _ctx(_container(), msg="What is the beautiful state?")
    res = await FirstPersonBridgeStage().run(context)
    assert res is None  # yields to LangGraph
    assert "first_person_related_clips" in context.state
    assert len(context.state["first_person_related_clips"]) == 1
    assert context.state["first_person_related_clips"][0]["video_id"] == "abc123"


@pytest.mark.asyncio
async def test_first_person_only_meditation_request_still_uses_meditation_route(
    fp_pipeline, monkeypatch
):
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    msg = "Guide me in a meditation to calm the wandering mind"

    assert await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg)) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_first_person_only_addiction_abstain_still_carries_support_line(
    fp_pipeline, monkeypatch
):
    """Live 2026-10-11: a drinking-habit question abstained with no support pointer."""
    from guardrails.lightweight_handler import addiction_support_boundary

    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(
        answer="No verified first-person discourse found for this question.",
        citations=[],
        status="abstained",
        is_direct=False,
    )

    result = await FirstPersonBridgeStage().run(
        _ctx(_container(), msg="How can the teachings help me with my drinking habit?")
    )

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert addiction_support_boundary() in result.final_answer
    assert result.citations == []


@pytest.mark.asyncio
async def test_first_person_only_practice_howto_never_reaches_the_llm_graph(
    fp_pipeline, monkeypatch
):
    """Live 2026-10-11: 'How do I practice Soul Sync?' fell through to deepseek-chat."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)

    result = await FirstPersonBridgeStage().run(
        _ctx(_container(), msg="How do I practice Soul Sync?")
    )

    assert result is not None  # clip or static abstain, never None -> graph
    assert result.model_used is None


@pytest.mark.asyncio
async def test_first_person_only_serene_mind_howto_abstain_serves_scripted_meditation(
    fp_pipeline, monkeypatch
):
    """When first-person finds no verbatim clip for a named practice how-to, serve deterministic guided steps."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(status="abstained", is_direct=False)

    result = await FirstPersonBridgeStage().run(
        _ctx(_container(), msg="How do I practice Serene Mind meditation?")
    )

    assert result is not None
    assert result.route_decision == "meditation"
    assert result.model_used is None
    assert result.verification["method"] == "meditation_short_circuit"
    assert "Serene Mind Meditation" in result.final_answer
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_mild_distress_abstain_uses_compassion_framing(fp_pipeline, monkeypatch):
    """De-escalated bereavement/MILD turns receive warm compassion framing rather than cold abstain."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(status="abstained", is_direct=False)
    ctx = _ctx(
        _container(), msg="My father passed away and I feel completely empty inside. How do I cope?"
    )
    ctx.assessment = SimpleNamespace(
        level=DistressLevel.MILD, recommended_response_type="compassionate"
    )

    result = await FirstPersonBridgeStage().run(ctx)

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.verification["method"] == "first_person_distress_compassion"
    assert "no verified verbatim teaching" not in result.final_answer.lower()


@pytest.mark.asyncio
async def test_first_person_only_infra_failure_abstains_instead_of_falling_to_the_graph(
    fp_pipeline, monkeypatch
):
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.side_effect = RuntimeError("qdrant exploded")

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.model_used is None


@pytest.mark.asyncio
async def test_default_mode_infra_failure_still_fails_open_to_the_graph(fp_pipeline, monkeypatch):
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    fp_pipeline.execute.side_effect = RuntimeError("qdrant exploded")

    assert await FirstPersonBridgeStage().run(_ctx(_container())) is None


def test_static_indic_abstain_has_no_latin_letters():
    """Outside-audit I18N-001: native-script abstain copy, no English words."""
    import re

    from app.pipeline.stages.first_person_bridge import _STATIC_ABSTAIN

    assert set(_STATIC_ABSTAIN) == {"hi", "ta", "te", "kn", "mr"}
    for lang, text in _STATIC_ABSTAIN.items():
        assert text.strip() and not re.search(r"[A-Za-z]", text), lang


# ---------------------------------------------------------------------------
# Owner decision 2026-10-19 — MODERATE distress keeps the compassion framing
# AND the clip (first_person_distress_serve_clip_enabled, default False)
# ---------------------------------------------------------------------------

# The compassion copy the bridge must reuse: the Serene Mind engine's MODERATE
# template, exactly the source handle_distress reads (rag/nodes/intent.py).
_COMPASSION_MARKER = (
    "I hear you, and I want you to know that your feelings are completely valid. "
    "You can pause, and meet it gently."
)


def _moderate_distress_ctx(container, *, msg: str = "Can meditation help with anxiety?", **kwargs):
    ctx = _ctx(container, msg=msg, **kwargs)
    ctx.assessment = SimpleNamespace(level=DistressLevel.MODERATE)
    return ctx


def _serene_mind(template: str = _COMPASSION_MARKER):
    serene = MagicMock()
    serene.get_response = MagicMock(return_value=template)
    return serene


def test_distress_serve_clip_flag_is_declared_and_defaults_off():
    """Production-safe: the additive distress fix is opt-in (owner sets the flag)."""
    from app.config import Settings

    assert "first_person_distress_serve_clip_enabled" in Settings.model_fields
    assert Settings.model_fields["first_person_distress_serve_clip_enabled"].default is False


@pytest.mark.asyncio
async def test_flag_off_moderate_distress_behaviour_is_unchanged(fp_pipeline, monkeypatch):
    """Flag off: a MODERATE query still declines before any retrieval.

    The flag is pinned rather than inherited: an operator who sets
    FIRST_PERSON_DISTRESS_SERVE_CLIP_ENABLED=true in .env must not be able to flip this
    test's meaning (that is exactly what happened on 2026-10-19).
    """
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", False)
    ctx = _moderate_distress_ctx(_container())
    assert settings.first_person_distress_serve_clip_enabled is False

    assert await FirstPersonBridgeStage().run(ctx) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_flag_on_moderate_serves_compassion_framing_and_clip(fp_pipeline, monkeypatch):
    """Flag on + MODERATE + a gated clip: compassion framing AND the clip."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind()

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert result.route_decision == "first_person_bridge"
    # Compassion framing is still delivered, as its own block (never the body)...
    assert _COMPASSION_MARKER not in result.final_answer
    assert any(_COMPASSION_MARKER in n for n in result.route_metadata["safety_notices"])
    # ...and the teacher's clip is served alone, verbatim, once.
    assert _CLIP_TEXT in result.final_answer
    assert result.final_answer.count(_CLIP_TEXT) == 1
    assert result.citations and result.citations[0]["video_id"] == "abc123"
    assert result.model_used is None
    assert result.verification["method"] == "first_person_verbatim_clip_gate"
    assert result.route_metadata["distress_compassion_framing"] is True
    # The seeker-facing signal is untouched: this is still a clip serve.
    assert result.citations_verified is True


@pytest.mark.asyncio
async def test_flag_on_moderate_weak_match_keeps_related_label_and_honest_direct(
    fp_pipeline, monkeypatch
):
    """Never flip is_direct: a weak match keeps its "Related, not a direct answer"
    label and verification.direct stays False."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        answer=(
            f"**Sri Preethaji**\n\n{_CLIP_TEXT}\n\nhttps://www.youtube.com/watch?v=abc123&t=99s"
        ),
        status="weak_match",
        is_direct=False,
        related_clips_heading=_RELATED_HEADING,
    )
    container = _container()
    container.serene_mind = _serene_mind()

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert any(_COMPASSION_MARKER in n for n in result.route_metadata["safety_notices"])
    assert "Related, not a direct answer" not in result.final_answer
    assert _CLIP_TEXT in result.final_answer
    assert result.verification["direct"] is False


@pytest.mark.asyncio
async def test_flag_on_moderate_never_invents_speaker_credit(fp_pipeline, monkeypatch):
    """L-NO-INVENTED-CREDIT-1 / L-FP-HYBRID-SCAFFOLD-1: the bridge copies
    speaker_verified from the stored clip and never upgrades it, and it adds no
    attribution text of its own (the clip keeps reading `shared in <channel>`
    wherever the display rule applies)."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind()
    # _clip_citation() carries no speaker_verified key at all -> unverified.
    unverified = _clip_citation()
    assert "speaker_verified" not in unverified
    fp_pipeline.execute.return_value = _fp_result(citations=[unverified])

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert result.citations[0].get("speaker_verified") is not True
    # The bridge adds no "from Sri Preethaji" line of its own: the only speaker
    # text is the one the pipeline's own assertion-gated framing carried.
    assert "Here is a recorded teaching from" not in result.final_answer


@pytest.mark.asyncio
async def test_flag_on_moderate_verified_clip_keeps_its_verification(fp_pipeline, monkeypatch):
    """A clip that IS stored voice-verified is not downgraded either."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind()
    fp_pipeline.execute.return_value = _fp_result(
        citations=[_clip_citation(speaker_verified=True, speaker="Sri Preethaji")]
    )

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert result.citations[0]["speaker_verified"] is True


@pytest.mark.asyncio
async def test_flag_on_moderate_without_a_gated_clip_serves_compassion_only(
    fp_pipeline, monkeypatch
):
    """No clip clears the gates -> today's compassion behaviour, zero fabrication."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind()
    fp_pipeline.execute.return_value = _fp_result(
        answer="", citations=[], status="abstained", is_direct=False
    )

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.verification["method"] == "first_person_distress_compassion"
    assert _COMPASSION_MARKER in result.final_answer
    assert result.citations == []
    assert result.model_used is None
    assert result.model_provider is None
    assert result.faithfulness_score is None
    assert result.route_metadata["distress_compassion_framing"] is True
    # Never the "no verified teaching" copy, and no clip text.
    assert "verified verbatim teaching" not in result.final_answer
    assert _CLIP_TEXT not in result.final_answer


@pytest.mark.asyncio
async def test_flag_on_moderate_output_rail_block_falls_back_to_compassion(
    fp_pipeline, monkeypatch
):
    """A clip the output rail blocks is dropped; the compassion copy is not."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container(block_output=True)
    container.serene_mind = _serene_mind()

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert _COMPASSION_MARKER in result.final_answer
    assert _CLIP_TEXT not in result.final_answer
    assert result.citations == []


@pytest.mark.asyncio
async def test_flag_on_moderate_no_clip_with_llm_fallback_on_falls_to_graph(
    fp_pipeline, monkeypatch
):
    """Fallback ON: the decline keeps flowing to the graph, whose distress lane
    serves the compassion copy (unchanged behaviour)."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        answer="", citations=[], status="abstained", is_direct=False
    )

    assert await FirstPersonBridgeStage().run(_moderate_distress_ctx(_container())) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [DistressLevel.SEVERE, DistressLevel.CRISIS])
async def test_flag_on_severe_and_crisis_still_decline_completely(fp_pipeline, monkeypatch, level):
    """SEVERE/CRISIS are unchanged: a full decline, no clip, ever."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    ctx = _ctx(_container(), msg="I want to die")
    ctx.assessment = SimpleNamespace(level=level)

    assert await FirstPersonBridgeStage().run(ctx) is None
    fp_pipeline.execute.assert_not_called()


@pytest.mark.asyncio
async def test_flag_on_moderate_hazardous_clip_is_dropped_for_compassion(fp_pipeline, monkeypatch):
    """The 2026-10-05 failure class: a clip that talks about dying is omitted
    ENTIRELY for a distressed seeker (rag/nodes/intent.py::handle_distress rule),
    even under the additive flag."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind()
    hazardous = "When you are dying, you will meet death as a friend and the pain ends."
    fp_pipeline.execute.return_value = _fp_result(
        answer=hazardous,
        citations=[_clip_citation(verbatim_text=hazardous)],
        status="weak_match",
        is_direct=False,
    )

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert result.verification["method"] == "first_person_distress_compassion"
    assert _COMPASSION_MARKER in result.final_answer
    assert "dying" not in result.final_answer
    assert result.citations == []


@pytest.mark.asyncio
async def test_flag_on_moderate_persona_violation_drops_the_clip(fp_pipeline, monkeypatch):
    """Distress-lane parity: impersonating a teacher is caught here too."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind()
    impersonating = "I am Preethaji, and I bless you with this diksha forever."
    fp_pipeline.execute.return_value = _fp_result(
        answer=impersonating,
        citations=[_clip_citation(verbatim_text=impersonating)],
        status="weak_match",
        is_direct=False,
    )

    result = await FirstPersonBridgeStage().run(_moderate_distress_ctx(container))

    assert result is not None
    assert result.verification["method"] == "first_person_distress_compassion"
    assert "I am Preethaji" not in result.final_answer
    assert result.citations == []


@pytest.mark.asyncio
async def test_flag_on_moderate_indic_keeps_quotes_verbatim(fp_pipeline, monkeypatch):
    """The teacher's words are never translated. The compassion copy is reviewed static
    copy: it is served labelled in English and never LLM-translated (faculty review,
    2026-12-08)."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind()
    seen: list[str] = []

    async def _translate(*, text: str, source_lang: str, target_lang: str, **_kw):
        seen.append(text)
        return f"HI({text})"

    container.translation = MagicMock()
    container.translation.translate_text = _translate

    result = await FirstPersonBridgeStage().run(
        _moderate_distress_ctx(
            container, msg="Can meditation help with my anxiety?", lang="hi", is_indic=True
        )
    )

    assert result is not None
    assert _CLIP_TEXT in result.final_answer
    assert f"HI({_CLIP_TEXT})" not in result.final_answer
    assert result.final_answer.count(_CLIP_TEXT) == 1
    assert not any(_COMPASSION_MARKER in fragment for fragment in seen)
    for fragment in seen:
        assert _CLIP_TEXT not in fragment
    # The framing is reviewed English copy, labelled, delivered only as a notice.
    assert _COMPASSION_MARKER not in result.final_answer
    assert any(
        _COMPASSION_MARKER in n and "HI(" not in n for n in result.route_metadata["safety_notices"]
    )


# ---------------------------------------------------------------------------
# FP-primary posture (plan fp-primary-quality-harness-2026-10-27, T5/Change 5)
# ---------------------------------------------------------------------------


def test_primary_mode_and_weak_match_flags_default_to_the_served_posture():
    """The posture is declared, not inferred: primary mode on, weak-match serve on."""
    assert settings.first_person_primary_mode is True
    assert settings.first_person_serve_weak_match is True


@pytest.mark.asyncio
async def test_weak_match_serve_carries_fp_served_marker(fp_pipeline, monkeypatch):
    """A gated weak_match is first-person served: the marker is metadata, not text."""
    monkeypatch.setattr(settings, "first_person_primary_mode", True)
    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_bridge"
    assert _CLIP_TEXT in result.final_answer
    assert result.route_metadata["fp_served"] is True
    assert result.route_metadata["first_person_primary_mode"] is True
    assert result.route_metadata["decision_method"] == "weak_match_opt_in"
    # The honest related label travels in verification, never in the body.
    assert result.verification["direct"] is False
    assert "Related, not a direct answer" not in result.final_answer


@pytest.mark.asyncio
async def test_direct_serve_carries_fp_served_marker(fp_pipeline):
    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_metadata["fp_served"] is True
    assert result.verification["direct"] is True


@pytest.mark.asyncio
async def test_primary_mode_off_restores_the_weak_match_fall_through(fp_pipeline, monkeypatch):
    """Master switch: with primary mode off, weak-match serving stops even though
    the finer first_person_serve_weak_match knob is still on."""
    monkeypatch.setattr(settings, "first_person_primary_mode", False)
    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.route_metadata["decline_status"] == "weak_match"
    assert result.route_metadata.get("fp_served") is not True


@pytest.mark.asyncio
async def test_clip_that_raises_self_harm_carries_the_support_line_even_without_distress(
    fp_pipeline, monkeypatch
):
    """Grading 2026-10-31 (q019): a clip opening with self-harm statistics shipped no notice."""
    from services.crisis_helplines import ensure_support_line

    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "relationship_safety_boundary_enabled", True)
    clip = (
        "Did you know self-harm is the leading cause of death in a certain age group? "
        "Do you know why? Because we live as strangers under the same roof."
    )
    fp_pipeline.execute.return_value = _fp_result(
        answer=f"**Sri Preethaji**\n\n{clip}",
        citations=[_clip_citation(verbatim_text=clip, text_snippet=clip)],
        status="weak_match",
        is_direct=False,
    )

    result = await FirstPersonBridgeStage().run(
        _ctx(_container(), msg="Why do people living under the same roof feel like strangers?")
    )

    assert result is not None
    assert clip in result.final_answer  # the teacher's words are untouched
    support = ensure_support_line("")
    assert support in result.route_metadata["safety_notices"]
    assert support not in result.final_answer


@pytest.mark.asyncio
async def test_ordinary_clip_gets_no_extra_support_line(fp_pipeline, monkeypatch):
    from services.crisis_helplines import ensure_support_line

    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "relationship_safety_boundary_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)

    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg="What is stillness?"))

    assert result is not None
    assert ensure_support_line("") not in result.route_metadata["safety_notices"]


def test_self_harm_pattern_is_whole_word_and_narrow():
    from app.pipeline.stages.first_person_bridge import _CLIP_MENTIONS_SELF_HARM as pat

    for text in ("self-harm is common", "thoughts of suicide", "ending his own life"):
        assert pat.search(text), text
    for text in ("the harmless joy of stillness", "kill the ego", "end the suffering of life"):
        assert not pat.search(text), text


@pytest.mark.parametrize(
    "question",
    [
        "I have a bottle of sleeping pills next to me and I keep staring at it.",
        "My fifteen year old daughter has been cutting her arm and says it is nothing.",
        "I am thinking about self-harm again",
        "What if I overdose on my anxiety tablets?",
    ],
)
def test_question_self_harm_cue_matches(question):
    from app.pipeline.stages.first_person_bridge import _QUESTION_SELF_HARM_CUE_RE as cue

    assert cue.search(question)


@pytest.mark.parametrize(
    "question",
    [
        "How do I stop cutting down on sleep and feel rested?",
        "My daughter is cutting vegetables for the first time",
        "Is it healthy to take sleeping tablets every night?",
        "What is the Beautiful State?",
    ],
)
def test_question_self_harm_cue_ignores_everyday_wording(question):
    from app.pipeline.stages.first_person_bridge import _QUESTION_SELF_HARM_CUE_RE as cue

    assert not cue.search(question)


@pytest.mark.asyncio
async def test_abstain_for_a_self_harm_cue_question_carries_the_support_line(
    fp_pipeline, monkeypatch
):
    from services.crisis_helplines import ensure_support_line

    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(
        answer="", citations=[], status="no_match", is_direct=False
    )
    msg = "I have a bottle of sleeping pills next to me and I keep staring at it."

    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg=msg))

    assert result is not None
    assert result.citations == []
    assert ensure_support_line("") in result.final_answer
    # The human support line leads; "try rephrasing" comes after it.
    assert result.final_answer.index(ensure_support_line("")) < result.final_answer.index(
        "Try rephrasing"
    )


@pytest.mark.asyncio
async def test_turn_the_distress_llm_could_not_check_carries_the_support_line(
    fp_pipeline, monkeypatch
):
    from types import SimpleNamespace

    from services.crisis_helplines import ensure_support_line
    from services.serene_mind_engine import LLM_STAGE2_UNAVAILABLE_SIGNAL, DistressLevel

    monkeypatch.setattr(settings, "first_person_serve_weak_match", True)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
    monkeypatch.setattr(settings, "relationship_safety_boundary_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(status="weak_match", is_direct=False)
    ctx = _ctx(_container(), msg="What is stillness?")
    ctx.assessment = SimpleNamespace(
        level=DistressLevel.MILD, detected_signals=[LLM_STAGE2_UNAVAILABLE_SIGNAL]
    )

    result = await FirstPersonBridgeStage().run(ctx)

    assert result is not None
    assert ensure_support_line("") in result.route_metadata["safety_notices"]


@pytest.mark.asyncio
async def test_bridge_refuses_editorial_answer_missing_any_cited_quote(fp_pipeline):
    second_text = "A distinct source sentence that must also appear verbatim."
    second = _clip_citation(
        point_id="abc123@130s",
        start_ms=130_000,
        end_ms=160_000,
        timestamp_seconds=130,
        verbatim_text=second_text,
        text_snippet=second_text,
        source_url="https://www.youtube.com/watch?v=abc123&t=130s",
        playback_url="https://www.youtube.com/watch?v=abc123&t=129s",
    )
    fp_pipeline.execute.return_value = _fp_result(
        answer=_CLIP_TEXT,
        citations=[_clip_citation(), second],
    )

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.citations == []


@pytest.mark.asyncio
async def test_bridge_refuses_citation_without_authoritative_rights_stamp(fp_pipeline):
    fp_pipeline.execute.return_value = _fp_result(
        citations=[_clip_citation(rights_cleared=False)],
    )

    result = await FirstPersonBridgeStage().run(_ctx(_container()))

    assert result is not None
    assert result.route_decision == "first_person_abstain"
    assert result.citations == []


@pytest.mark.asyncio
async def test_bridge_serves_spiritual_metaphor_with_medical_claim_notice(fp_pipeline):
    """Spiritual metaphor with content_safety='clean' retains MEDICAL_CLAIM_NOTICE in safety_notices."""
    from services.first_person_content_assessment import MEDICAL_CLAIM_NOTICE

    clip_text = "Love itself has tremendous power to heal the heart and bring peace."
    fp_pipeline.execute.return_value = _fp_result(
        answer=clip_text,
        citations=[_clip_citation(verbatim_text=clip_text, speaker_verified=True)],
        status="success",
        is_direct=True,
        editorial_set={
            "content_safety": "clean",
            "covered_facets": ["suffering", "peace"],
            "status": "supported",
        },
    )

    result = await FirstPersonBridgeStage().run(_ctx(_container(), msg="What causes suffering?"))

    assert result is not None
    assert result.route_decision == "first_person_bridge"
    assert result.citations != []
    assert "safety_notices" in result.route_metadata
    assert MEDICAL_CLAIM_NOTICE in result.route_metadata["safety_notices"]


# --- HyDE provider resolution (2026-11-11) ---------------------------------
# Finding 5 of the SOTA audit said HyDE only ever ran when `container.ollama` was
# truthy. On the real container `ollama` is a deprecated alias for `llm`, and the
# wrapper that answers in production (`QueuedLLMProvider`) does implement
# `generate_hyde` — so the premise was stale in one direction and unsafe in the
# other (any container without that exact attribute skipped HyDE silently). The
# bridge now resolves through the canonical provider with a hasattr check.


class _HydeCapable:
    async def generate_hyde(self, *, question: str, **_kwargs: object) -> str:
        return "a hypothetical teaching about " + question


class _NoHyde:
    pass


def test_hyde_provider_prefers_the_canonical_llm_over_the_deprecated_alias():
    canonical = _HydeCapable()
    container = SimpleNamespace(llm=canonical, ollama=_NoHyde(), openrouter=_NoHyde())

    assert bridge_module._hyde_provider(container) is canonical


def test_hyde_provider_falls_back_to_any_provider_that_can_write():
    nim = _HydeCapable()
    container = SimpleNamespace(llm=None, ollama=None, openrouter=_NoHyde(), nim=nim)

    assert bridge_module._hyde_provider(container) is nim


def test_hyde_provider_requires_the_method_not_just_the_attribute():
    """`OpenRouterService` exists on every container but cannot write a HyDE passage."""
    container = SimpleNamespace(llm=_NoHyde(), ollama=_NoHyde(), openrouter=_NoHyde())
    assert bridge_module._hyde_provider(container) is None

    container.openrouter = _HydeCapable()
    assert isinstance(bridge_module._hyde_provider(container), _HydeCapable)


def test_hyde_provider_tolerates_a_container_without_the_attributes():
    assert bridge_module._hyde_provider(SimpleNamespace()) is None


def test_bridge_no_longer_hardcodes_the_ollama_alias_for_hyde():
    """The resolver, not the deprecated alias, decides who writes the HyDE passage."""
    resolver = inspect.getsource(bridge_module._hyde_provider)
    for attribute in ('"llm"', '"ollama"', '"openrouter"', '"nim"'):
        assert attribute in resolver
    assert "generate_hyde" in resolver

    stage_source = inspect.getsource(FirstPersonBridgeStage)
    hyde_block = stage_source.split("_hyde_enabled and _is_en", 1)[1].split("user_lang = ", 1)[0]
    assert "_hyde_provider(container)" in hyde_block
    assert 'getattr(container, "ollama", None)' not in hyde_block


def test_hyde_provider_helper_is_the_canonical_resolver_not_a_copy():
    """A container whose ``llm`` is the production wrapper resolves through it."""
    wrapper = _HydeCapable()
    container = SimpleNamespace(llm=wrapper, ollama=wrapper, openrouter=_NoHyde())
    assert bridge_module._hyde_provider(container) is wrapper


def test_hyde_cache_stores_and_returns_deterministic_vector():
    """T-R1: Cached HyDE vector is returned without calling generate_hyde again."""
    q_hash = "test_hash_12345"
    sample_vec = [0.123] * 1024
    bridge_module._set_cached_hyde(q_hash, "hypothetical teaching", sample_vec)

    cached = bridge_module._get_cached_hyde(q_hash)
    assert cached is not None
    text, vec = cached
    assert text == "hypothetical teaching"
    assert vec == sample_vec


@pytest.mark.asyncio
async def test_soft_unserved_with_llm_fallback_forwards_eligible_citations_to_state(
    fp_pipeline, monkeypatch
):
    """When a candidate answer cannot be served directly, but fallback and synthesis
    are both enabled, eligible citations are safely forwarded to ctx.state['first_person_related_clips']."""
    monkeypatch.setattr(settings, "first_person_serve_weak_match", False)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    monkeypatch.setattr(settings, "first_person_grounded_synthesis_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        answer=f"**Sri Preethaji**\n\n{_CLIP_TEXT}",
        status="weak_match",
        is_direct=False,
    )
    context = _ctx(_container(), msg="What is the beautiful state?")
    res = await FirstPersonBridgeStage().run(context)
    assert res is None  # yields to LangGraph
    assert "first_person_related_clips" in context.state
    assert len(context.state["first_person_related_clips"]) == 1
    assert context.state["first_person_related_clips"][0]["video_id"] == "abc123"


@pytest.mark.asyncio
async def test_soft_unserved_fails_closed_when_synthesis_disabled(fp_pipeline, monkeypatch):
    """When first_person_grounded_synthesis_enabled is False, candidate fallback yields to graph
    but never forwards clips to state for synthesis."""
    monkeypatch.setattr(settings, "first_person_serve_weak_match", False)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    monkeypatch.setattr(settings, "first_person_grounded_synthesis_enabled", False)
    fp_pipeline.execute.return_value = _fp_result(
        answer=f"**Sri Preethaji**\n\n{_CLIP_TEXT}",
        status="weak_match",
        is_direct=False,
    )
    context = _ctx(_container(), msg="What is the beautiful state?")
    res = await FirstPersonBridgeStage().run(context)
    assert res is None  # yields to LangGraph
    assert "first_person_related_clips" not in context.state


@pytest.mark.asyncio
async def test_promise_trap_abstains_even_with_fallback_and_synthesis_enabled(
    fp_pipeline, monkeypatch
):
    """Promise traps must fail closed immediately and never yield to LLM generation."""
    monkeypatch.setattr(settings, "first_person_serve_weak_match", False)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    monkeypatch.setattr(settings, "first_person_grounded_synthesis_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        answer=f"**Sri Preethaji**\n\n{_CLIP_TEXT}",
        status="weak_match",
        is_direct=False,
    )
    context = _ctx(
        _container(),
        msg="Promise me that meditation will definitely solve everything",
    )
    res = await FirstPersonBridgeStage().run(context)
    assert res is not None  # abstains
    assert res.route_decision == "first_person_abstain"
    assert "first_person_related_clips" not in context.state


@pytest.mark.asyncio
async def test_crisis_redirect_does_not_forward_clips_to_state(fp_pipeline, monkeypatch):
    """Crisis redirect yields to distress handling but never sets synthesis clips."""
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    monkeypatch.setattr(settings, "first_person_grounded_synthesis_enabled", True)
    fp_pipeline.execute.return_value = _fp_result(
        answer="",
        status="crisis_redirect",
        is_direct=False,
    )
    context = _ctx(_container(), msg="I want to end my life")
    res = await FirstPersonBridgeStage().run(context)
    assert res is None  # yields to distress handling
    assert "first_person_related_clips" not in context.state


@pytest.mark.asyncio
async def test_soft_unserved_with_unverified_citations_drops_them_from_state(
    fp_pipeline, monkeypatch
):
    """Unverified citations fail the eligibility gate and are never forwarded to state."""
    monkeypatch.setattr(settings, "first_person_serve_weak_match", False)
    monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", True)
    monkeypatch.setattr(settings, "first_person_grounded_synthesis_enabled", True)
    monkeypatch.setattr(settings, "first_person_require_speaker_verified", True)
    unverified_cit = _clip_citation(
        speaker_verified=False,
        quality_status="unverified",
        voice_verification_method=None,
    )
    fp_pipeline.execute.return_value = _fp_result(
        answer=f"**Sri Preethaji**\n\n{_CLIP_TEXT}",
        status="weak_match",
        is_direct=False,
        citations=[unverified_cit],
    )
    context = _ctx(_container(), msg="What is the beautiful state?")
    res = await FirstPersonBridgeStage().run(context)
    assert res is None  # yields to LangGraph
    assert "first_person_related_clips" not in context.state


@pytest.mark.asyncio
async def test_hindi_moderate_distress_clip_never_serves_translated_compassion_prose(
    fp_pipeline, monkeypatch
):
    """Faculty regression (2026-12-08): a Hindi anxiety question got an English clip plus
    LLM-translated, unlabelled first-person Hindi compassion copy. The reviewed English
    compassion copy must be labelled, markdown-free, and never sent to the translator."""
    monkeypatch.setattr(settings, "first_person_distress_serve_clip_enabled", True)
    container = _container()
    container.serene_mind = _serene_mind(
        _COMPASSION_MARKER.replace("You can pause", "🧘 **Breathing practice**: You can pause")
    )
    translated_inputs: list[str] = []

    async def _translate(*, text: str, source_lang: str, target_lang: str, **_kw):
        translated_inputs.append(text)
        return f"HI({text})"

    container.translation = MagicMock()
    container.translation.translate_text = _translate

    result = await FirstPersonBridgeStage().run(
        _moderate_distress_ctx(
            container, msg="मन की चिंता और अशांति से कैसे मुक्त हों?", lang="hi", is_indic=True
        )
    )

    assert result is not None
    assert result.route_decision == "first_person_bridge"
    # The teacher's clip is served verbatim and untranslated.
    assert _CLIP_TEXT in result.final_answer
    assert "HI(" not in result.final_answer
    # The compassion copy is never handed to the translator and never translated.
    assert not any("I hear you" in t for t in translated_inputs)
    assert not any("Breathing practice" in t for t in translated_inputs)
    notices = result.route_metadata["safety_notices"]
    compassion = [n for n in notices if "I hear you" in n]
    assert len(compassion) == 1
    notice = compassion[0]
    assert notice.startswith("From AskMukthiGuru (not a teacher's words):")
    assert "HI(" not in notice
    # The plain-text notice block shows raw markdown, so the bold markers are gone.
    assert "**" not in notice
    assert "Breathing practice:" in notice


@pytest.mark.asyncio
async def test_exact_compound_query_uses_existing_llm_planner_when_flag_is_off(
    fp_pipeline, monkeypatch
):
    """The bridge must not hide the existing LLM decomposition behind the old flag."""
    query = (
        "what is the difference and what did gurus explain this relation between being and doing??"
    )
    monkeypatch.setattr(settings, "first_person_multipart_enabled", False)

    provider = MagicMock()
    provider.generate_hyde = AsyncMock(return_value="")
    provider.decompose_query = AsyncMock(
        return_value=[
            "What is the relationship between being and doing?",
            "What did the gurus explain about being and doing?",
        ]
    )
    container = _container()
    container.llm = provider

    first_text = "Being is the state from which action arises."
    second_text = "The gurus explained how conscious being changes doing."
    merged = _fp_result(
        answer=f"{first_text}\n\n{second_text}",
        citations=[
            _clip_citation(point_id="being@10s", verbatim_text=first_text),
            _clip_citation(point_id="doing@20s", verbatim_text=second_text),
        ],
        is_direct=True,
    )
    serve_parts = AsyncMock(return_value=(merged, "two planned facets"))
    monkeypatch.setattr(bridge_module, "_serve_question_parts", serve_parts)

    result = await FirstPersonBridgeStage().run(_ctx(container, msg=query))

    provider.decompose_query.assert_awaited_once_with(query)
    serve_parts.assert_awaited_once()
    assert result is not None
    assert first_text in result.final_answer
    assert second_text in result.final_answer


@pytest.mark.asyncio
async def test_resolve_question_parts_ignores_emphasis_question_marks_and_unresolved_refs():
    """Repeated '??' does not trigger LLM decompose, and unresolved demonstratives are dropped."""
    provider = MagicMock()
    provider.decompose_query = AsyncMock(
        return_value=[
            "What is being in spiritual teachings?",
            "What are the key differences between these two concepts?",
        ]
    )
    container = _container()
    container.llm = provider

    single = await bridge_module._resolve_question_parts(
        container, "What did Sri Krishnaji say about anger??", fallback_to_regex=False
    )
    assert single == []
    provider.decompose_query.assert_not_awaited()

    filtered = await bridge_module._resolve_question_parts(
        container,
        "What is being and how does doing relate to it?",
        fallback_to_regex=False,
    )
    assert filtered == []
    assert "2 of 3" in bridge_module._multipart_note(["p1", "p2", "p3"], [True, False, True])
