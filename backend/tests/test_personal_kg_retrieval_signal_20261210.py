# ruff: noqa: F811
"""Personal-KG retrieval signal (owner decision 2026-12-10), default OFF.

Why these tests: the KG may only nudge RETRIEVAL. Chat is first-person
verbatim-only (root CLAUDE.md invariants 1, 15, 26), so we pin that (a) flag off
means the KG is never touched, (b) only ontology concept labels (never memory
text) reach the retrieval embedding, (c) the gates/confidence still receive the
seeker's original question and vectors, (d) no consent / anonymous / failure
means no expansion, and (e) an expanded turn bypasses the shared
(language, message) exact cache.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.pipeline.stages.first_person_bridge import FirstPersonBridgeStage
from services import chat_evidence
from services.personal_kg_signal import concept_terms_from_graph
from tests.test_first_person_bridge import (  # noqa: F401
    _bridge_gates,
    _clip_citation,
    _container,
    _ctx,
    _fp_result,
    fp_pipeline,
)

MEMORY_TEXT = "I am recovering from alcoholism and my father died"
GRAPH = {
    "nodes": [
        {"id": "user:u", "label": "You", "type": "User"},
        {"id": "memory:1", "label": MEMORY_TEXT[:30], "type": "Memory", "content": MEMORY_TEXT},
        {"id": "concept:Beautiful State", "label": "Beautiful State", "type": "Concept"},
        {"id": "concept:Meditation", "label": "Serene Mind", "type": "Practice"},
        {"id": "concept:Krishnaji", "label": "Krishnaji", "type": "Teacher"},
    ],
    "edges": [
        {"source": "user:u", "target": "memory:1", "label": "HAS_MEMORY"},
        {"source": "memory:1", "target": "concept:Beautiful State", "label": "RELATES_TO"},
        {"source": "memory:1", "target": "concept:Meditation", "label": "RELATES_TO"},
        {"source": "memory:1", "target": "concept:Krishnaji", "label": "RELATES_TO"},
    ],
}
QUESTION = "What is suffering?"


@pytest.fixture
def served(monkeypatch):
    """Capture the kwargs the bridge hands the serving lane."""
    captured: dict = {}

    async def _fake(serve, pipeline, **kwargs):
        captured.update(kwargs)
        return _fp_result(citations=[_clip_citation()], is_direct=True)

    monkeypatch.setattr(chat_evidence, "serve_first_person_with_current_evidence", _fake)
    return captured


def _setup(
    monkeypatch, *, flag=True, consent="rcpt-1", user_id="11111111-1111-1111-1111-111111111111"
):
    monkeypatch.setattr(settings, "personal_kg_retrieval_signal_enabled", flag)
    consent_mock = AsyncMock(return_value=consent)
    monkeypatch.setattr(
        "app.pipeline.stages.first_person_bridge.active_consent_receipt_id", consent_mock
    )
    # Other seeker-signal readers use the same consent function; keep them inert here.
    monkeypatch.setattr("services.seeker.consent.active_consent_receipt_id", consent_mock)
    monkeypatch.setattr(
        "app.pipeline.stages.first_person_bridge.comprehension_diversity_signals",
        AsyncMock(return_value=[]),
    )
    container = _container()
    dim = int(settings.embedding_dimension)

    async def _encode(text):
        # Original question -> axis 0; any text carrying KG terms -> axis 1.
        vec = [0.0] * dim
        vec[1 if "Beautiful State" in text else 0] = 1.0
        return {"dense": vec, "sparse": {}}

    container.embedding.encode_single_full_async = AsyncMock(side_effect=_encode)
    container.memory_service_v2 = MagicMock()
    container.memory_service_v2.build_personal_knowledge_graph = AsyncMock(return_value=GRAPH)
    ctx = _ctx(container, msg=QUESTION)
    ctx.user_id = user_id
    monkeypatch.setattr(settings, "first_person_hyde_enabled", False)
    return container, ctx


def test_terms_are_ontology_labels_only():
    terms = concept_terms_from_graph(GRAPH)
    assert terms == ["Beautiful State", "Serene Mind"]  # no Teacher, Memory, User
    assert all(MEMORY_TEXT[:10] not in t for t in terms)


@pytest.mark.asyncio
async def test_flag_off_never_calls_kg_and_query_unchanged(fp_pipeline, served, monkeypatch):
    container, ctx = _setup(monkeypatch, flag=False)
    await FirstPersonBridgeStage().run(ctx)
    container.memory_service_v2.build_personal_knowledge_graph.assert_not_called()
    assert ctx.state["personal_kg_status"] == "off"
    assert served["query_dense_vector"] == served["confidence_query_dense"]
    assert served["retrieval_query"] == QUESTION


@pytest.mark.asyncio
async def test_flag_on_with_consent_expands_retrieval_only(fp_pipeline, served, monkeypatch):
    container, ctx = _setup(monkeypatch)
    await FirstPersonBridgeStage().run(ctx)

    container.memory_service_v2.build_personal_knowledge_graph.assert_awaited_once()
    assert ctx.state["personal_kg_status"] == "applied"
    assert ctx.state["personal_kg_terms"] == ["Beautiful State", "Serene Mind"]
    # Retrieval vector moved toward the expansion; gate inputs did not (invariant 26).
    assert served["query_dense_vector"] != served["confidence_query_dense"]
    assert served["query_dense_vector"][1] > 0.0
    assert served["confidence_query_dense"][1] == 0.0
    assert served["retrieval_query"] == QUESTION
    assert served["query"] == QUESTION
    # Memory text never entered any text the embedder saw.
    texts = [c.args[0] for c in container.embedding.encode_single_full_async.await_args_list]
    assert all(MEMORY_TEXT not in t and "alcoholism" not in t for t in texts)
    # Personalised retrieval must not touch the shared exact cache.
    assert ctx.cache_bypass is True
    assert served["cache_bypass"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "consent,user_id", [(None, "11111111-1111-1111-1111-111111111111"), (None, "anon:abc")]
)
async def test_no_consent_or_anonymous_not_called(
    fp_pipeline, served, monkeypatch, consent, user_id
):
    container, ctx = _setup(monkeypatch, consent=consent, user_id=user_id)
    await FirstPersonBridgeStage().run(ctx)
    container.memory_service_v2.build_personal_knowledge_graph.assert_not_called()
    assert ctx.state["personal_kg_status"] == "no_consent"
    assert served["query_dense_vector"] == served["confidence_query_dense"]
    assert not ctx.cache_bypass


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("neo4j down")])
async def test_failure_or_timeout_means_no_expansion(fp_pipeline, served, monkeypatch, failure):
    container, ctx = _setup(monkeypatch)
    container.memory_service_v2.build_personal_knowledge_graph = AsyncMock(side_effect=failure)
    await FirstPersonBridgeStage().run(ctx)
    assert ctx.state["personal_kg_status"] == "failed"
    assert ctx.state["personal_kg_terms"] == []
    assert served["query_dense_vector"] == served["confidence_query_dense"]
    assert not ctx.cache_bypass


@pytest.mark.asyncio
async def test_slow_graph_is_cut_off(fp_pipeline, served, monkeypatch):
    monkeypatch.setattr("services.personal_kg_signal.KG_TIMEOUT_S", 0.01)
    container, ctx = _setup(monkeypatch)

    async def _slow(*a, **k):
        await asyncio.sleep(1)

    container.memory_service_v2.build_personal_knowledge_graph = _slow
    await FirstPersonBridgeStage().run(ctx)
    assert ctx.state["personal_kg_status"] == "failed"


@pytest.mark.asyncio
async def test_empty_graph_is_empty_status(fp_pipeline, served, monkeypatch):
    container, ctx = _setup(monkeypatch)
    container.memory_service_v2.build_personal_knowledge_graph = AsyncMock(
        return_value={"nodes": [], "edges": []}
    )
    await FirstPersonBridgeStage().run(ctx)
    assert ctx.state["personal_kg_status"] == "empty"
    assert not ctx.cache_bypass


@pytest.mark.asyncio
async def test_multipart_turn_reports_skipped_multipart_not_applied(
    fp_pipeline, served, monkeypatch
):
    """Parts embed from their own text, so the whole-question expansion never reaches them."""
    import app.pipeline.stages.first_person_bridge as bridge_module

    container, ctx = _setup(monkeypatch)
    container.llm = MagicMock()
    container.llm.generate_hyde = AsyncMock(return_value="")
    parts = ["What is the nature of suffering?", "How do I practice the Beautiful State?"]
    monkeypatch.setattr(bridge_module, "_resolve_question_parts", AsyncMock(return_value=parts))
    merged = _fp_result(citations=[_clip_citation()], is_direct=True)
    monkeypatch.setattr(
        bridge_module, "_serve_question_parts", AsyncMock(return_value=(merged, "two facets"))
    )
    await FirstPersonBridgeStage().run(ctx)
    assert ctx.state["personal_kg_status"] == "skipped_multipart"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [RuntimeError("provider down"), TimeoutError(), ValueError("empty"), OSError("net")],
)
async def test_hyde_failure_stays_fail_open(fp_pipeline, served, monkeypatch, exc):
    from app.pipeline.stages import first_person_bridge as bridge_module

    container, ctx = _setup(monkeypatch, flag=False)
    monkeypatch.setattr(settings, "first_person_hyde_enabled", True)
    bridge_module._HYDE_CACHE.clear()
    container.llm = MagicMock()
    container.llm.generate_hyde = AsyncMock(side_effect=exc)
    await FirstPersonBridgeStage().run(ctx)
    assert served["query_dense_vector"] == served["confidence_query_dense"]  # original query


def test_hyde_catch_is_a_named_tuple_not_broad_exception():
    import inspect

    from app.pipeline.stages import first_person_bridge as bridge_module

    assert "except Exception as _hyde_exc" not in inspect.getsource(bridge_module)
    assert Exception not in bridge_module._HYDE_FAIL_OPEN_ERRORS
