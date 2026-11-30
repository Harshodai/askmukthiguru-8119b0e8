"""Regression tests for PR #131 post-deploy incident root-cause fixes."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import Settings, settings
from app.pipeline.result import PipelineResult
from services import first_person_judge as judge

_REPO = Path(__file__).resolve().parents[2]


def test_span_range_schema_for_pins_exact_clip_count_without_mutating_constants():
    base_snapshot = json.dumps(judge.JUDGE_JSON_SCHEMA, sort_keys=True)
    span_snapshot = json.dumps(judge.JUDGE_JSON_SCHEMA_SPAN_RANGE, sort_keys=True)

    bounded = judge._span_range_schema_for(1)
    scores_schema = bounded["json_schema"]["schema"]["properties"]["scores"]
    assert scores_schema["minItems"] == 1
    assert scores_schema["maxItems"] == 1

    assert json.dumps(judge.JUDGE_JSON_SCHEMA, sort_keys=True) == base_snapshot
    assert json.dumps(judge.JUDGE_JSON_SCHEMA_SPAN_RANGE, sort_keys=True) == span_snapshot
    assert "clip index i=N" in judge.JUDGE_SPAN_RANGE_BLOCK


@pytest.mark.asyncio
async def test_judge_select_async_passes_bounded_span_schema(monkeypatch):
    monkeypatch.setattr(settings, "first_person_judge_enabled", True, raising=False)
    monkeypatch.setattr(settings, "first_person_judge_model", "stub/judge", raising=False)
    monkeypatch.setattr(settings, "first_person_relevance_min_score", 2, raising=False)

    calls: list[dict] = []

    class _FakeLLM:
        async def generate(self, **kwargs):
            calls.append(kwargs)
            return json.dumps(
                {
                    "scores": [{"i": 0, "relevance": 3, "answers": True}],
                    "question_answerable": True,
                    "span_start": 0,
                    "span_end": 1,
                }
            )

    chosen = await judge.judge_select_async(
        "How do I deal with anger?",
        [{"span_texts": ["First span.", "Second span.", "Third span."], "hit_positions": [0]}],
        _FakeLLM(),
        minimum=2,
        timeout_s=5.0,
    )
    assert chosen == 0
    assert len(calls) == 1
    scores_schema = calls[0]["response_format"]["json_schema"]["schema"]["properties"]["scores"]
    assert scores_schema["minItems"] == 1
    assert scores_schema["maxItems"] == 1


@pytest.mark.parametrize(
    "route,expected_public_model",
    [
        ("off_topic_domain_boundary", None),
        ("crisis_redirect", None),
        ("first_person_bridge", None),
        ("first_person_abstain", None),
        ("fast", "anthropic/claude-haiku-5.5"),
    ],
)
def test_with_token_usage_preserves_static_refusal_and_verbatim_model_used(
    route, expected_public_model
):
    base = PipelineResult(
        final_answer="Test reply",
        intent="OFF_TOPIC" if "off_topic" in route else "QUERY",
        trace_id="trace-1",
        latency_ms=100,
        model_used=None,
        model_provider=None,
        route_decision=route,
    )
    updated = base.with_token_usage(
        prompt_tokens=420,
        completion_tokens=15,
        cost_estimate=0.00012,
        model_used="anthropic/claude-haiku-5.5",
        model_provider="openrouter",
    )
    assert updated.model_used == expected_public_model
    assert updated.prompt_tokens == 420
    assert updated.completion_tokens == 15
    assert updated.cost_estimate == pytest.approx(0.00012)
    assert updated.telemetry_model == "anthropic/claude-haiku-5.5"
    assert updated.telemetry_provider == "openrouter"
    chat_dict = updated.to_chat_response()
    assert "telemetry_model" not in chat_dict
    assert chat_dict["model_used"] == expected_public_model


def test_flush_qdrant_passes_api_key_and_handles_collection_scoped_403(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "flush_cache_under_test_403", _REPO / "scripts" / "ops" / "flush_cache.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    monkeypatch.setenv("QDRANT_API_KEY", "scoped-jwt-token")

    class _FakeForbidden(Exception):
        status_code = 403

    created_clients: list[dict] = []
    deleted_points: list[str] = []

    class _FakeQdrantClient:
        def __init__(self, **kwargs):
            created_clients.append(kwargs)

        def get_collections(self):
            return SimpleNamespace(
                collections=[SimpleNamespace(name="mukthi_semantic_cache_1024d")]
            )

        def delete_collection(self, name):
            raise _FakeForbidden("Forbidden: Global access is required")

        def delete(self, *, collection_name, points_selector, wait):
            deleted_points.append(collection_name)

        def create_collection(self, **kwargs):
            raise _FakeForbidden("Forbidden: Global access is required")

    monkeypatch.setitem(
        sys.modules,
        "qdrant_client",
        SimpleNamespace(QdrantClient=_FakeQdrantClient),
    )
    monkeypatch.setitem(
        sys.modules,
        "qdrant_client.models",
        SimpleNamespace(
            Distance=SimpleNamespace(COSINE="Cosine"),
            Filter=lambda **kw: MagicMock(),
            FilterSelector=lambda **kw: MagicMock(),
            VectorParams=lambda **kw: MagicMock(),
        ),
    )

    out = mod._flush_qdrant(
        "http://qdrant.railway.internal:6333",
        ("mukthi_semantic_cache_1024d", "semantic_cache"),
    )
    assert created_clients[0]["api_key"] == "scoped-jwt-token"
    assert out == {
        "mukthi_semantic_cache_1024d": "cleared_points",
        "semantic_cache": "absent",
    }
    assert deleted_points == ["mukthi_semantic_cache_1024d"]


def test_llm_queue_and_http_pool_defaults_support_concurrent_burst():
    assert Settings.model_fields["llm_queue_max_concurrent"].default >= 24
    assert Settings.model_fields["http_max_connections"].default >= 80
    assert Settings.model_fields["http_pool_max_connections"].default >= 80


def test_build_csp_allows_data_and_blob_media_for_voice_playback():
    from app.security_utils import build_csp

    csp = build_csp("nonce-xyz")
    assert "media-src 'self' data: blob:;" in csp


@pytest.mark.asyncio
async def test_get_admins_does_not_query_missing_created_at_column(monkeypatch):
    from unittest.mock import patch

    from app import telemetry_db

    selected: list[str] = []

    class _RolesTbl:
        def select(self, cols):
            selected.append(cols)
            return self

        def eq(self, *args):
            return self

        def limit(self, *args):
            return self

        def execute(self):
            return SimpleNamespace(
                data=[{"id": "row-1", "user_id": "uid-admin-1", "role": "admin"}]
            )

    mock_client = MagicMock()
    mock_client.table.return_value = _RolesTbl()

    with (
        patch.object(telemetry_db, "_get_client", return_value=mock_client),
        patch.object(
            telemetry_db,
            "_list_auth_users_sync",
            return_value=[
                {
                    "id": "uid-admin-1",
                    "email": "admin@ekam.org",
                    "created_at": "2026-11-30T10:00:00Z",
                }
            ],
        ),
    ):
        rows = await telemetry_db.get_admins()

    assert selected == ["id, user_id, role"]
    assert "created_at" not in selected[0]
    assert rows == [
        {
            "id": "uid-admin-1",
            "email": "admin@ekam.org",
            "role": "admin",
            "created_at": "2026-11-30T10:00:00Z",
        }
    ]


def test_okf_compiler_embed_texts_chunks_large_batches():
    from unittest.mock import patch

    from services.memory import compiler

    batch_sizes: list[int] = []

    class _FakeEmbedSvc:
        def encode(self, batch):
            batch_sizes.append(len(batch))
            return [[0.1] * 4 for _ in batch]

    texts = [f"teaching-{i}" for i in range(40)]
    with patch("services.embedding_service.get_embedding_service", return_value=_FakeEmbedSvc()):
        vectors = compiler._embed_texts(texts)

    assert len(vectors) == 40
    assert batch_sizes == [16, 16, 8]
    assert max(batch_sizes) <= compiler._EMBED_BATCH_SIZE


def test_first_person_claims_yields_for_live_logistics_queries(monkeypatch):
    from rag import pipeline_registry

    monkeypatch.setattr(Settings, "live_logistics_enabled", True, raising=False)
    from app.config import settings

    monkeypatch.setattr(settings, "live_logistics_enabled", True)
    assert (
        pipeline_registry._first_person_claims(
            {
                "question": "What are the upcoming events on ekam.org with Sri Preethaji and Sri Krishnaji?",
                "domain_route": "teaching",
            }
        )
        is False
    )
    assert (
        pipeline_registry._first_person_claims(
            {
                "question": "What does Sri Krishnaji teach about stillness?",
                "domain_route": "teaching",
            }
        )
        is True
    )


def test_official_sitemap_fallback_parses_ekam_events(monkeypatch):
    from unittest.mock import patch

    from services import web_search_service

    web_search_service._SITEMAP_CACHE.clear()
    ddg_202_html = b"<html><body><title>DuckDuckGo</title></body></html>"
    sitemap_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        b"<url><loc>https://www.ekam.org/oneness-health-festival-sep-2026-facts-resources</loc></url>"
        b"<url><loc>https://www.ekam.org/guru-darshan-facts</loc></url>"
        b"</urlset>"
    )
    page_html = (
        b"<html><head><title>Guru Darshan Facts | Ekam</title>"
        b'<meta name="description" content="Official schedule and registration details at Ekam." />'
        b"</head></html>"
    )

    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self, _n: int = -1) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=10):
        url = getattr(req, "full_url", str(req))
        if "duckduckgo.com" in url:
            return _FakeResp(ddg_202_html)
        if "sitemap.xml" in url:
            return _FakeResp(sitemap_xml)
        return _FakeResp(page_html)

    with patch.object(web_search_service, "urlopen", side_effect=_fake_urlopen):
        results = web_search_service.DuckDuckGoProvider._ddg_html_sync_search(
            "(site:ekam.org OR site:theonenessmovement.org) Guru Darshan upcoming events",
            5,
        )

    assert len(results) >= 1
    assert any("ekam.org/" in r["url"] for r in results)
    assert any("Guru Darshan Facts | Ekam" in r["title"] for r in results)


@pytest.mark.asyncio
async def test_pipeline_coordinator_populates_spans_for_short_circuit_routes(monkeypatch):
    from app.pipeline.pipeline_coordinator import PipelineCoordinator
    from app.pipeline.result import PipelineResult
    from app.pipeline.stages.stage_runner import StageRunner

    async def _fake_run(stages, ctx, coordinator=None):
        ctx.stage_telemetry.append(
            {
                "stage": "off_topic_short_circuit",
                "start_ms": 1.0,
                "duration_ms": 12.5,
                "status": "short_circuit",
            }
        )
        return PipelineResult(
            final_answer="Outside domain.",
            intent="OUT_OF_SCOPE",
            trace_id=ctx.trace_id,
            route_decision="off_topic_domain_boundary",
            spans=[],
        )

    monkeypatch.setattr(StageRunner, "run", staticmethod(_fake_run))
    coordinator = PipelineCoordinator(container=MagicMock())
    monkeypatch.setattr(coordinator, "_build_context_aware_cache_key", lambda *a, **kw: "k")
    monkeypatch.setattr(
        coordinator,
        "_resolve_scope_cache_key",
        lambda *a, **kw: None,
        raising=False,
    )
    res = await coordinator.execute(
        user_msg="What is the capital of France?",
        preferred_lang="en",
        chat_body=SimpleNamespace(incognito=True, cache_bypass=True, messages=[]),
    )
    assert res.spans
    assert any(s.get("span_name") == "pipeline.off_topic_short_circuit" for s in res.spans)
