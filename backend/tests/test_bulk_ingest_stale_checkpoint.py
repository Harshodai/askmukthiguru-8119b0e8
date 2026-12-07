"""Bulk checkpoint decisions must never substitute for canonical registration."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ingestion" / "bulk_ingest_video.py"
_spec = importlib.util.spec_from_file_location("bulk_scoped_test", _SCRIPT)
mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mod
_spec.loader.exec_module(mod)
URL = "https://www.youtube.com/watch?v=abcdefghijk"


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.setattr(mod.settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    monkeypatch.delenv("AUDIT_LLM_PROVIDER", raising=False)
    checkpoint = MagicMock()
    checkpoint.redis_client = MagicMock()
    checkpoint.acquire_lock.return_value = True
    monkeypatch.setattr(mod, "IngestionCheckpoint", lambda **_: checkpoint)
    qdrant = MagicMock()
    monkeypatch.setattr(mod, "QdrantService", lambda: qdrant)
    monkeypatch.setattr(mod, "EmbeddingService", MagicMock)
    monkeypatch.setattr(mod, "OpenRouterService", MagicMock)
    data = {"content": "version one", "rows": {}, "calls": [], "unavailable": False}

    def make_pipeline(**kwargs):
        corpus = kwargs["corpus_id"]
        pipeline = MagicMock()
        pipeline._raptor = None

        async def ingest(source, **kw):
            data["calls"].append((source, kw["tenant_id"], corpus))
            if data["unavailable"]:
                raise RuntimeError("registry unavailable")
            key = (kw["tenant_id"], corpus, mod.canonical_governed_video_id(source))
            versions = data["rows"].setdefault(key, [])
            if data["content"] not in versions:
                versions.append(data["content"])
            return {"status": "success", "chunks_indexed": 0}

        pipeline.ingest_url = ingest
        return pipeline

    monkeypatch.setattr(mod, "IngestionPipeline", make_pipeline)
    return checkpoint, qdrant, data


def run(tenant="a", corpus="one", source=URL):
    return asyncio.run(
        mod.bulk_ingest_async([source], tenant_id=tenant, corpus_id=corpus, enable_okf=False)
    )


def test_replays_current_content_and_scopes_same_url(harness):
    checkpoint, qdrant, data = harness
    assert run()["status"] == "complete"
    key_a = checkpoint.acquire_lock.call_args.args[0]
    assert run()["status"] == "complete"
    assert checkpoint.acquire_lock.call_args.args[0] == key_a
    assert data["rows"][("a", "one", "abcdefghijk")] == ["version one"]
    data["content"] = "corrected version"
    assert run()["status"] == "complete"
    assert data["rows"][("a", "one", "abcdefghijk")] == ["version one", "corrected version"]
    assert run(tenant="b")["status"] == "complete"
    key_b = checkpoint.acquire_lock.call_args.args[0]
    assert run(corpus="two")["status"] == "complete"
    key_c = checkpoint.acquire_lock.call_args.args[0]
    assert len({key_a, key_b, key_c}) == 3
    assert checkpoint.tenant_id == "a"
    assert len(data["rows"]) == 3
    checkpoint.is_processed.assert_not_called()
    checkpoint.save.assert_not_called()
    qdrant.check_source_exists.assert_not_called()


def test_aliases_share_source_lock(harness):
    checkpoint, _, _ = harness
    run()
    first = checkpoint.acquire_lock.call_args.args[0]
    run(source="https://youtu.be/abcdefghijk")
    assert checkpoint.acquire_lock.call_args.args[0] == first


def test_caption_registration_checksum_tracks_corrections_and_scope():
    from ingest.caption_timing_intake import register_video_caption_track

    store = MagicMock()
    store.register_source.side_effect = lambda **kw: kw["source_checksum"]

    def register(tenant, corpus, text):
        return register_video_caption_track(
            store,
            corpus_id=corpus,
            tenant_id=tenant,
            video_id="abcdefghijk",
            title="fixture",
            language="en",
            tags=[],
            cues=[{"start_time_ms": 0, "end_time_ms": 1000, "text": text}],
        )[0]

    first = register("a", "one", "Original caption")
    assert register("a", "one", "Original caption") == first
    assert register("a", "one", "Corrected caption") != first
    register("b", "one", "Original caption")
    tenant_b = store.register_source.call_args.kwargs
    register("a", "two", "Original caption")
    corpus_two = store.register_source.call_args.kwargs
    assert (tenant_b["tenant_id"], tenant_b["corpus_id"]) == ("b", "one")
    assert (corpus_two["tenant_id"], corpus_two["corpus_id"]) == ("a", "two")
    assert tenant_b["spans"][0].evidence_id != corpus_two["spans"][0].evidence_id
    assert tenant_b["assign_timed_release_version"] is True


def test_lock_contention_and_unknown_store_fail_closed(harness):
    checkpoint, _, data = harness
    checkpoint.acquire_lock.return_value = False
    assert run()["status"] == "failed"
    assert data["calls"] == []
    checkpoint.acquire_lock.assert_called_once()
    checkpoint.release_lock.assert_not_called()
    checkpoint.redis_client = None
    result = run()
    assert result["status"] == "failed"
    assert result["results"][0]["error"] == "lock_store_unavailable"
    assert data["calls"] == []


def test_batch_limit_reports_unexamined_sources(harness):
    _, _, data = harness
    sources = [URL, "https://www.youtube.com/watch?v=abcdefghij2"]
    result = asyncio.run(
        mod.bulk_ingest_async(sources, tenant_id="a", corpus_id="one", batch_size=1)
    )
    assert result["status"] == "partial"
    assert result["scan_truncated"] is True
    assert [call[0] for call in data["calls"]] == [URL]


def test_registry_outage_never_reports_success(harness):
    checkpoint, _, data = harness
    data["unavailable"] = True
    result = run()
    assert result["status"] == "failed"
    assert not data["rows"]
    checkpoint.release_lock.assert_called_once_with(checkpoint.acquire_lock.call_args.args[0])


def test_missing_scope_and_unsupported_sources_refused(harness, monkeypatch):
    monkeypatch.delenv("INGEST_TENANT_ID", raising=False)
    monkeypatch.delenv("TENANT_ID", raising=False)
    monkeypatch.delenv("INGEST_CORPUS_ID", raising=False)
    monkeypatch.delenv("DEFAULT_CORPUS_ID", raising=False)
    with pytest.raises(ValueError, match="tenant_id"):
        run(tenant="")
    with pytest.raises(ValueError, match="corpus_id"):
        run(corpus="")
    with pytest.raises(ValueError, match="individual governed"):
        run(source="/tmp/file.mp4")
    monkeypatch.setattr(mod.settings, "canonical_evidence_timed_caption_intake_enabled", False)
    with pytest.raises(ValueError, match="governed timed-caption"):
        run()


def test_playlist_context_never_reaches_dispatch(harness):
    """Sol P1: a watch URL validated as one video may still carry list=/index=.
    IngestionPipeline.ingest_url checks is_playlist_url before the video branch, so
    forwarding the raw URL would fan out a whole playlist under a single-video lease.
    """
    from ingest.youtube_loader import is_channel_url, is_playlist_url

    checkpoint, _, data = harness
    playlist_url = URL + "&list=PLxxxxxxxxxxxxxxxx&index=3"
    # Lane 8a: a watch URL carrying list= is now classified as one video, not a playlist.
    assert not is_playlist_url(playlist_url)
    assert run(source=playlist_url)["status"] == "complete"
    dispatched = [call[0] for call in data["calls"]]
    assert dispatched == ["https://www.youtube.com/watch?v=abcdefghijk"]
    assert not any(is_playlist_url(u) or is_channel_url(u) for u in dispatched)
    # Same lease as the bare video URL: list= does not widen the lock scope.
    key = checkpoint.acquire_lock.call_args.args[0]
    run()
    assert checkpoint.acquire_lock.call_args.args[0] == key


def test_playlist_context_routes_through_single_video_pipeline(harness, monkeypatch):
    from ingest import pipeline as pipeline_module

    actual = object.__new__(pipeline_module.IngestionPipeline)
    actual._raptor = None
    actual._notify = MagicMock()
    actual._ingest_timed_youtube = AsyncMock(
        return_value={"status": "success", "chunks_indexed": 0}
    )
    playlist_discovery = MagicMock(side_effect=AssertionError("playlist discovery was invoked"))
    monkeypatch.setattr(pipeline_module, "get_playlist_video_urls", playlist_discovery)

    async def ingest_url(url, **kwargs):
        return await actual._ingest_url_impl(url, **kwargs)

    actual.ingest_url = ingest_url
    monkeypatch.setattr(mod, "IngestionPipeline", lambda **kwargs: actual)
    result = run(source=URL + "&list=PLxxxxxxxxxxxxxxxx&index=3")

    assert result["status"] == "complete"
    actual._ingest_timed_youtube.assert_awaited_once()
    assert actual._ingest_timed_youtube.await_args.args[:2] == ("abcdefghijk", "a")
    playlist_discovery.assert_not_called()
