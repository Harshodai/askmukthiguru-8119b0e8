"""Tests for Task 3: shadow and flag-gated SemanticUnderstandingEngine pre-graph routing."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.mark.asyncio
async def test_off_topic_stage_shadow_mode_records_semantic_engine_without_changing_route(
    monkeypatch,
):
    from app.config import settings
    from app.pipeline.stages.context import PipelineContext
    from app.pipeline.stages.off_topic_stage import OffTopicStage

    monkeypatch.setattr(settings, "semantic_engine_routing_shadow_enabled", True)
    monkeypatch.setattr(settings, "semantic_engine_routing_enabled", False)

    def fake_encode(texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            low = t.lower()
            if "compare" in low or "differ" in low:
                out.append([0.0, 1.0, 0.0])
            else:
                out.append([1.0, 0.0, 0.0])
        return out

    container = SimpleNamespace(embedding=SimpleNamespace(encode=fake_encode))
    ctx = PipelineContext(
        container=container,
        coordinator=MagicMock(),
        request=SimpleNamespace(),
        user_msg="Compare Sri Preethaji and Sri Krishnaji on fear",
        user_id="u1",
        state={"user_msg_en": "Compare Sri Preethaji and Sri Krishnaji on fear"},
    )
    res = await OffTopicStage().run(ctx)
    assert res is None
    shadow = ctx.route_metadata.get("semantic_engine_shadow")
    assert isinstance(shadow, dict)
    assert shadow["intent"] == "comparative_teachers"
    assert shadow["strategy"] == "comparative_teachers"
    assert shadow["method"] == "embedding_semantic"


@pytest.mark.asyncio
async def test_active_semantic_routing_preserves_moderate_distress_carveout(monkeypatch):
    from app.config import settings
    from app.pipeline.stages.context import PipelineContext
    from app.pipeline.stages.off_topic_stage import OffTopicStage
    from services.serene_mind_engine import DistressLevel

    monkeypatch.setattr(settings, "semantic_engine_routing_shadow_enabled", True)
    monkeypatch.setattr(settings, "semantic_engine_routing_enabled", True)
    monkeypatch.setattr(settings, "off_topic_domain_boundary_enabled", True)

    def fake_encode(texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            low = t.lower()
            if "python" in low or "stock" in low or "france" in low or "code" in low:
                out.append([0.0, 0.0, 1.0])
            else:
                out.append([1.0, 0.0, 0.0])
        return out

    container = SimpleNamespace(embedding=SimpleNamespace(encode=fake_encode))
    ctx = PipelineContext(
        container=container,
        coordinator=MagicMock(),
        request=SimpleNamespace(),
        user_msg="Write a python script while I am overwhelmed",
        user_id="u1",
        assessment=SimpleNamespace(level=DistressLevel.MODERATE),
        state={"user_msg_en": "Write a python script while I am overwhelmed"},
    )
    res = await OffTopicStage().run(ctx)
    assert res is None
    assert ctx.route_metadata.get("decision") != "off_topic_domain_boundary"


@pytest.mark.asyncio
async def test_active_semantic_routing_maps_confusion_and_comparative_to_deep_graph(monkeypatch):
    from app.config import settings
    from app.orchestrator_utils import select_graph_for_query

    monkeypatch.setattr(settings, "semantic_engine_routing_shadow_enabled", True)
    monkeypatch.setattr(settings, "semantic_engine_routing_enabled", True)

    def fake_encode(texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            low = t.lower()
            if "confused" in low or "didn't understand" in low or "differently" in low:
                out.append([0.0, 1.0, 0.0])
            else:
                out.append([1.0, 0.0, 0.0])
        return out

    container = SimpleNamespace(embedding=SimpleNamespace(encode=fake_encode))
    tier = await select_graph_for_query(
        "I am confused and didn't understand that explanation",
        container=container,
        detected_intent="FACTUAL",
    )
    assert tier == "deep"
