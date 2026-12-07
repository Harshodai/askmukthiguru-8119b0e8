"""Row 26.3.6 (teachings epistemic label) and 26.9.3 (chat retrieval span)."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest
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
        assert tip["is_direct_answer"] is False
        assert tip["directness"] == "related_not_direct"


def test_tip_is_never_labelled_verbatim_without_hash_evidence():
    # Cleaned excerpts have no per-span hash, so they must not claim verbatim.
    tip = _build_payload([CURATED_FALLBACK_TIPS[0]])["tips"][0]
    assert tip["epistemic_category"] == EpistemicCategory.PARAPHRASE.value
    assert tip["is_direct_answer"] is False
    assert tip["directness"] == "related_not_direct"


def test_explicit_category_is_preserved():
    tip = {"text": "t", "epistemic_category": "verified_correction"}
    built = _build_payload([tip])["tips"][0]
    assert built["epistemic_category"] == "verified_correction"
    assert built["is_direct_answer"] is False
    assert built["directness"] == "related_not_direct"


@pytest.mark.asyncio
async def test_teachings_library_and_curated_carry_epistemic_and_directness_metadata(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.api import teachings as teachings_api
    from app.config import settings

    monkeypatch.setattr(settings, "first_person_collection", "first_person_v10")
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", False)
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", False)

    rows = [
        (
            "pt-1",
            {
                "evidence_id": "ev-lib-1",
                "source_id": "src-lib-1",
                "source_type": "video",
                "source_url": "https://www.youtube.com/watch?v=valid123456",
                "source_title": "Stillness Discourse",
                "domain_rights_status": "licensed",
                "rights_cleared": True,
                "is_verbatim": True,
                "speaker_verified": True,
                "guru_id": "preethaji",
                "verbatim_text": "When awareness rests in stillness, division dissolves naturally.",
                "start_ms": 1000,
                "end_ms": 9000,
                "pedagogical_role": "direct",
            },
        )
    ]
    monkeypatch.setattr(
        teachings_api,
        "_fetch_library_candidates",
        AsyncMock(return_value=(rows, False)),
    )
    monkeypatch.setattr(teachings_api, "source_is_authoritatively_licensed", lambda **_kw: True)
    monkeypatch.setattr(teachings_api, "video_is_blocked", lambda _v: False)
    monkeypatch.setattr(teachings_api, "citations_current", AsyncMock(return_value=True))

    container = SimpleNamespace(
        qdrant_client=object(),
        qdrant=None,
        first_person_store=None,
        first_person_context_store=None,
    )
    res = await teachings_api.get_teachings_library(
        q=None, topic=None, teacher=None, pedagogical_role=None, limit=12, container=container
    )
    assert res["total"] == 1
    item = res["items"][0]
    assert item["epistemic_category"] == EpistemicCategory.VERBATIM_EVIDENCE.value
    assert item["is_direct_answer"] is False
    assert item["directness"] == "related_not_direct"

    curated = await teachings_api.get_curated_teachings(user={"id": "admin", "is_superuser": True})
    assert curated
    assert all(
        normalize_epistemic_category(entry["epistemic_category"]) is not None
        and entry["is_direct_answer"] is False
        and entry["directness"] == "related_not_direct"
        for entry in curated
    )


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
