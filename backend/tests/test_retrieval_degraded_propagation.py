"""Tests for Task 1: propagating degraded_stores and stores_unavailable through LangGraph."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.mark.asyncio
async def test_embedding_failure_marks_stores_unavailable_in_retrieval_state(monkeypatch):
    import services.chat_evidence as chat_evidence
    from app.config import settings
    from rag.nodes.retrieval import retrieve_documents

    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    monkeypatch.setattr(settings, "is_production", False)

    fake_embedding = MagicMock()

    async def _fail_embed(_q):
        raise TimeoutError("embedding timed out")

    fake_embedding.encode_single_full_async = _fail_embed
    fake_container = SimpleNamespace(
        embedding=fake_embedding,
        qdrant_client=MagicMock(),
        memgraph_driver=None,
    )
    monkeypatch.setattr("app.dependencies.get_container", lambda: fake_container)
    monkeypatch.setattr(
        "services.evidence_adapters.qdrant_projection.governed_collection_name", lambda: "gov_col"
    )
    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", lambda *a, **kw: {})

    result = await retrieve_documents(
        {
            "question": "What is the beautiful state?",
            "tenant_id": "oneness",
            "corpus_id": "askmukthiguru",
        }
    )
    assert result["documents"] == []
    assert result["stores_unavailable"] is True
    assert result["retrieval_abstain_reason"] == "stores_unavailable"
    assert any(entry.startswith("embedding:") for entry in result["degraded_stores"])


@pytest.mark.asyncio
async def test_generate_and_format_do_not_mark_stores_unavailable_as_faithful(monkeypatch):
    from rag.nodes.generation import format_final_answer, generate_answer

    state = {
        "question": "What is the beautiful state?",
        "documents": [],
        "relevant_docs": [],
        "intent": "QUERY",
        "query_tier": "tier2_simple",
        "general_knowledge_mode": False,
        "stores_unavailable": True,
        "degraded_stores": ["qdrant:TimeoutError"],
        "retrieval_abstain_reason": "stores_unavailable",
        "evaluation_trace": {},
    }

    gen_out = await generate_answer(state)
    assert gen_out["grounding_state"] == "system_error"
    assert gen_out["is_faithful"] is False
    assert gen_out["route_decision"] == "stores_unavailable"
    assert gen_out["verification"]["passed"] is False
    assert gen_out["verification"]["method"] == "stores_unavailable"

    fmt_state = {**state, **gen_out}
    fmt_out = await format_final_answer(fmt_state)
    assert fmt_out["grounding_state"] == "system_error"
    assert fmt_out["is_faithful"] is False
    assert fmt_out["route_decision"] == "stores_unavailable"
    assert fmt_out["verification"]["passed"] is False
    assert fmt_out["citations"] == []


@pytest.mark.asyncio
async def test_short_circuit_preserves_stores_unavailable_status():
    from rag.nodes.short_circuit import handle_fallback

    out = await handle_fallback(
        {
            "question": "What is the beautiful state?",
            "relevant_docs": [],
            "stores_unavailable": True,
            "degraded_stores": ["qdrant:ConnectionError"],
            "retrieval_abstain_reason": "stores_unavailable",
        }
    )
    assert out["route_decision"] == "stores_unavailable"
    assert out["grounding_state"] == "system_error"
    assert out["is_faithful"] is False
    assert out["verification"]["passed"] is False
    assert out["verification"]["abstain_cause"] == "system_unavailable"


@pytest.mark.asyncio
async def test_verification_nodes_preserve_stores_unavailable_status():
    from rag.nodes.verification import reflect_on_answer, verify_answer

    state = {
        "question": "What is the beautiful state?",
        "answer": "Unavailable",
        "relevant_docs": [],
        "stores_unavailable": True,
        "route_decision": "stores_unavailable",
        "verification": {"passed": False, "method": "stores_unavailable"},
    }
    refl = await reflect_on_answer(state)
    assert refl["grounding_state"] == "system_error"
    assert refl["verification"]["passed"] is False
    assert refl["needs_correction"] is False

    ver = await verify_answer(state)
    assert ver["grounding_state"] == "system_error"
    assert ver["verification"]["passed"] is False
    assert ver["is_faithful"] is False


@pytest.mark.asyncio
async def test_cache_update_skips_stores_unavailable_result(monkeypatch):
    from app.pipeline.stages.cache_stage import CacheUpdateStage
    from app.pipeline.stages.context import PipelineContext

    exact_cache = MagicMock()
    semantic_cache = MagicMock()
    semantic_cache.is_available = True
    container = SimpleNamespace(exact_cache=exact_cache, semantic_cache=semantic_cache)
    ctx = PipelineContext(
        container=container,
        coordinator=MagicMock(),
        request=SimpleNamespace(),
        user_msg="What is the beautiful state?",
        preferred_lang="en",
        meditation_step=0,
        session_id="s1",
        user={"id": "u1"},
        is_benchmark=False,
        stream_queue=None,
        trace_id="t1",
        start_time=0.0,
        job_id=None,
        cache_key="k1",
        query_for_embedding="What is the beautiful state?",
        is_indic=False,
        user_id="u1",
        stable_session_id="s1",
        final_answer="The teaching service is temporarily unavailable.",
        intent="QUERY",
        citations=[],
        graph_result={"grounding_state": "system_error", "route_decision": "stores_unavailable"},
    )
    await CacheUpdateStage().run(ctx)
    exact_cache.put.assert_not_called()
    semantic_cache.put.assert_not_called()
