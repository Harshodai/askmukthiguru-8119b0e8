"""A1: durable failed-source record + idempotent replay for the legacy playlist path.

REAL: `_ingest_playlist` control flow, the JSON-file `IngestionCheckpoint` backend (state is
re-read through a FRESH instance over the same file to prove it survives a restart), the
`FailedSourceLedger`, and the replay script's `replay_pending`.
FIXTURE-BACKED: Qdrant, embedder, LLM, Redis/Supabase (forced off), YouTube transcript fetch.
Proves the record/replay contract, not cross-process behaviour against real stores.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from ingest.failed_sources import FailedSourceLedger
from ingest.handlers.checkpoint import IngestionCheckpoint
from ingest.pipeline import IngestionPipeline

PL = "https://youtube.com/playlist?list=PL1"


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    from app.config import settings

    ckpt_file = tmp_path / "ckpt.json"
    monkeypatch.setattr(settings, "use_adaptive_chunking", False)
    monkeypatch.setattr(settings, "use_boundary_chunker", False)
    monkeypatch.setattr(settings, "use_hyper_extract_enrichment", False)
    monkeypatch.setattr(settings, "redis_url", "", raising=False)
    monkeypatch.setattr(settings, "supabase_url", "", raising=False)
    monkeypatch.setattr(
        "ingest.pipeline.IngestionCheckpoint",
        lambda *a, **k: IngestionCheckpoint(filepath=str(ckpt_file)),
    )
    monkeypatch.setattr("ingest.pipeline.is_valid_text_deterministic", lambda text: (True, ""))
    monkeypatch.setattr("ingest.pipeline.clean_transcript", lambda text: text)
    monkeypatch.setattr("ingest.pipeline._okf_extract_for_video", AsyncMock())
    p = IngestionPipeline(MagicMock(), MagicMock(), MagicMock())
    p._auditor.run = AsyncMock(return_value=MagicMock(passed=True, score=90, reasons=[]))
    p._corrector.correct_transcript = AsyncMock(side_effect=lambda text, url: text)
    p._raptor.build_tree = AsyncMock(return_value=1)
    p._raptor.summarize_parent_chunks = AsyncMock(side_effect=lambda c: c)
    p._lightrag = None
    p._split_text = MagicMock(return_value=["chunk"])
    p._embed_and_index = MagicMock(return_value=1)
    p._backup_before_reindex = MagicMock(return_value=None)
    p._rollback_reindex = MagicMock()
    p._ckpt_file = ckpt_file
    return p


def _videos(*ids):
    return [{"url": f"https://www.youtube.com/watch?v={i}", "title": i} for i in ids]


def _patch(monkeypatch, videos, fetch):
    monkeypatch.setattr("ingest.pipeline.get_playlist_video_urls", lambda url: videos)
    monkeypatch.setattr("ingest.pipeline.fetch_transcripts_concurrent", fetch)


def _ledger(pipeline) -> FailedSourceLedger:
    # A brand-new checkpoint instance each time == a process restart over the same file.
    return FailedSourceLedger(
        IngestionCheckpoint(filepath=str(pipeline._ckpt_file)), pipeline._corpus_id
    )


@pytest.mark.asyncio
async def test_failed_member_writes_one_record_and_repeat_increments(pipeline, monkeypatch):
    vids = _videos("aaaaaaaaaaa", "bbbbbbbbbbb")
    fetch = AsyncMock(return_value=[{"text": "ok text"}, {"text": "", "error": "no captions"}])
    _patch(monkeypatch, vids, fetch)

    await pipeline._ingest_playlist(PL)
    recs = _ledger(pipeline).pending()
    assert len(recs) == 1
    rec = recs[0]
    assert rec["source_identity"] == "bbbbbbbbbbb"
    assert rec["source_url"] == vids[1]["url"]
    assert rec["attempt_count"] == 1
    assert rec["playlist_url"] == PL and rec["index"] == 1 and rec["total"] == 2
    assert rec["error_class"] and "no captions" in rec["error"]

    # Same failure again: upsert, not a second row.
    fetch.return_value = [{"text": "", "error": "no captions"}]
    _patch(monkeypatch, vids, fetch)
    await pipeline._ingest_playlist(PL)
    recs = _ledger(pipeline).pending()
    assert len(recs) == 1 and recs[0]["attempt_count"] == 2


@pytest.mark.asyncio
async def test_record_survives_restart_over_same_backing_file(pipeline, monkeypatch):
    vids = _videos("aaaaaaaaaaa")
    _patch(monkeypatch, vids, AsyncMock(return_value=[{"text": "", "error": "blocked"}]))
    await pipeline._ingest_playlist(PL)

    fresh = _ledger(pipeline)
    assert [r["source_identity"] for r in fresh.pending()] == ["aaaaaaaaaaa"]


@pytest.mark.asyncio
async def test_successful_members_leave_no_record(pipeline, monkeypatch):
    vids = _videos("aaaaaaaaaaa")
    _patch(monkeypatch, vids, AsyncMock(return_value=[{"text": "fine"}]))
    await pipeline._ingest_playlist(PL)
    assert _ledger(pipeline).pending() == []


def _load_replay():
    path = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "replay_failed_ingest.py"
    spec = importlib.util.spec_from_file_location("replay_failed_ingest", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["replay_failed_ingest"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.asyncio
async def test_replay_is_idempotent_and_marks_record(pipeline, monkeypatch):
    vids = _videos("aaaaaaaaaaa")
    _patch(monkeypatch, vids, AsyncMock(return_value=[{"text": "", "error": "blocked"}]))
    await pipeline._ingest_playlist(PL)
    replay = _load_replay()
    ingest = AsyncMock(return_value={"status": "success"})

    first = await replay.replay_pending(_ledger(pipeline), ingest)
    second = await replay.replay_pending(_ledger(pipeline), ingest)

    assert ingest.await_count == 1  # second call must not ingest again
    assert first == {"replayed": 1, "failed": 0}
    assert second == {"replayed": 0, "failed": 0}
    assert _ledger(pipeline).pending() == []


@pytest.mark.asyncio
async def test_replay_failure_stays_pending_and_counts_attempt(pipeline, monkeypatch):
    vids = _videos("aaaaaaaaaaa")
    _patch(monkeypatch, vids, AsyncMock(return_value=[{"text": "", "error": "blocked"}]))
    await pipeline._ingest_playlist(PL)
    replay = _load_replay()

    res = await replay.replay_pending(
        _ledger(pipeline), AsyncMock(return_value={"status": "error", "message": "still bad"})
    )
    assert res == {"replayed": 0, "failed": 1}
    recs = _ledger(pipeline).pending()
    assert len(recs) == 1 and recs[0]["attempt_count"] == 2


@pytest.mark.asyncio
async def test_replay_exception_stays_pending(pipeline, monkeypatch):
    vids = _videos("aaaaaaaaaaa")
    _patch(monkeypatch, vids, AsyncMock(return_value=[{"text": "", "error": "blocked"}]))
    await pipeline._ingest_playlist(PL)
    replay = _load_replay()
    res = await replay.replay_pending(_ledger(pipeline), AsyncMock(side_effect=RuntimeError("x")))
    assert res == {"replayed": 0, "failed": 1}
    assert len(_ledger(pipeline).pending()) == 1
