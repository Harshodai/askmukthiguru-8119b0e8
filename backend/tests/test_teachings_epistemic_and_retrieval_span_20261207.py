"""Row 26.3.6 (teachings epistemic label) and 26.9.3 (chat retrieval span)."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.api.teachings import CURATED_FALLBACK_TIPS, _build_payload
from domain.evidence_contract import EpistemicCategory
from services.chat_epistemic import normalize_epistemic_category


def test_every_served_tip_carries_a_canonical_epistemic_category():
    tips = [
        *CURATED_FALLBACK_TIPS,
        {"text": "x" * 60, "teacher": "T", "video_id": "abcdefghijk", "start_ms": 5},
    ]
    for tip in _build_payload(tips)["tips"]:
        assert normalize_epistemic_category(tip["epistemic_category"]) is not None


def test_tip_is_never_labelled_verbatim_without_hash_evidence():
    # Cleaned excerpts have no per-span hash, so they must not claim verbatim.
    tip = _build_payload([CURATED_FALLBACK_TIPS[0]])["tips"][0]
    assert tip["epistemic_category"] == EpistemicCategory.PARAPHRASE.value


def test_explicit_category_is_preserved():
    tip = {"text": "t", "epistemic_category": "verified_correction"}
    assert _build_payload([tip])["tips"][0]["epistemic_category"] == "verified_correction"


def test_retrieval_emits_workflow_span_without_query_text(monkeypatch):
    from rag.nodes import retrieval

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)

    qdrant = Mock(spec=["search"])
    qdrant.search = Mock(return_value=[])
    embedder = Mock()
    secret = "my private question text"
    out = asyncio.run(
        retrieval.retrieve_for_single_query(
            secret,
            [],
            None,
            "GENERAL",
            [],
            embedder,
            qdrant,
            query_embedding={"dense": [0.0], "sparse": {}},
        )
    )
    assert isinstance(out, list)
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert "chat.retrieve" in spans
    assert secret not in str(dict(spans["chat.retrieve"].attributes))
