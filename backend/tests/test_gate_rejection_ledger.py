"""Regressions for chokepoint gate rejection ledger and metrics (DE-0.5)."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from app.metrics import (
    CORPUS_GATE_REJECTIONS_PERSISTED_TOTAL,
    INGEST_QUALITY_GATE_REJECTIONS_TOTAL,
)
from ingest.quality_gate import RejectionLedgerPersistenceError, record_gate_rejections
from services.qdrant.indexer import QdrantIndexer
from services.qdrant.utils import QdrantUtils


def test_chokepoint_reject_persists_row_and_increments_metric():
    """DE-0.5: When select_clean rejects chunks at storage chokepoint, persist row and increment metrics with layer='chokepoint'."""
    client = MagicMock()
    indexer = QdrantIndexer.__new__(QdrantIndexer)
    indexer._client = client
    indexer._collection = "governed_corpus"
    indexer._utils = QdrantUtils()

    mock_supabase = MagicMock()
    mock_table = MagicMock()
    mock_supabase.table.return_value = mock_table
    inserted_rows: list[dict] = []

    def fake_insert(rows):
        inserted_rows.extend(rows)
        ret = MagicMock()
        ret.execute.return_value = MagicMock(data=rows)
        return ret

    mock_table.insert.side_effect = fake_insert

    # Get starting metric counts
    chokepoint_labels = {"reason": "artifact_detected", "tier": "chokepoint", "layer": "chokepoint"}
    initial_rejections = INGEST_QUALITY_GATE_REJECTIONS_TOTAL.labels(
        **chokepoint_labels
    )._value.get()
    initial_persisted = CORPUS_GATE_REJECTIONS_PERSISTED_TOTAL._value.get()

    artifact_chunk = (
        "My task is to extract teachings from this transcript. Spiritual teaching here."
    )
    source_url = "https://example.org/talk-with-artifact"

    with patch("app.telemetry_db._get_client", return_value=mock_supabase):
        upserted_count = indexer.upsert_chunks(
            texts=[artifact_chunk],
            vectors=[[0.1] * 8],
            metadatas=[{"source_url": source_url, "chunk_index": 0}],
        )

    # All chunks were rejected by select_clean
    assert upserted_count == 0
    client.upsert.assert_not_called()

    # Verify metric increment with layer="chokepoint" and tier="chokepoint"
    new_rejections = INGEST_QUALITY_GATE_REJECTIONS_TOTAL.labels(**chokepoint_labels)._value.get()
    assert new_rejections == initial_rejections + 1

    # Verify persisted metric incremented
    new_persisted = CORPUS_GATE_REJECTIONS_PERSISTED_TOTAL._value.get()
    assert new_persisted == initial_persisted + 1

    # Verify corpus_gate_rejections table insert
    mock_supabase.table.assert_called_with("corpus_gate_rejections")
    assert len(inserted_rows) == 1
    row = inserted_rows[0]
    assert row["source_url"] == source_url
    assert row["chunk_index"] == 0
    assert row["gate_layer"] == "chokepoint"
    assert row["reason"] == "artifact_detected"
    assert "My task is to" in row["matched_span"]
    assert "point_id" in row and row["point_id"]


def test_telemetry_db_is_disabled_under_pytest(monkeypatch):
    """The suite must not write to the live telemetry database.

    ``backend/.env`` carries real Supabase credentials, so any test that reached a
    persistence path inserted rows into the live ``public.corpus_gate_rejections``
    table. A suite run on 2026-11-12 moved it from 3,088 to 3,112 rows; 23 rows
    carry a ``MagicMock`` in ``gate_layer`` because a mocked verdict was formatted
    into the column. Tests that assert persistence patch ``_get_client`` itself,
    which replaces the function the guard lives in.
    """
    import app.telemetry_db as telemetry_db

    monkeypatch.delenv("ALLOW_TELEMETRY_DB_IN_TESTS", raising=False)
    monkeypatch.setitem(__import__("os").environ, "PYTEST_CURRENT_TEST", "tests/x.py::t (call)")
    monkeypatch.setattr(telemetry_db, "_cached_supabase_client", None)
    assert telemetry_db._telemetry_db_allowed() is False
    assert telemetry_db._get_client() is None


def test_telemetry_db_guard_can_be_opted_into(monkeypatch):
    import app.telemetry_db as telemetry_db

    monkeypatch.setenv("ALLOW_TELEMETRY_DB_IN_TESTS", "1")
    assert telemetry_db._telemetry_db_allowed() is True


# ── Row 26.4.5: every ingestion adapter writes to the X40 ledger ─────────────────────────────────
_ARTIFACT = "My task is to extract teachings from this transcript. Spiritual teaching here."


def _ledger():
    """A fake Supabase client that records every row inserted into the ledger."""
    client = MagicMock()
    rows: list[dict] = []

    def insert(payload):
        rows.extend(payload if isinstance(payload, list) else [payload])
        return MagicMock()

    client.table.return_value.insert.side_effect = insert
    return client, rows


def test_ledger_helper_reuses_pipeline_persist_function():
    client, rows = _ledger()
    with patch("app.telemetry_db._get_client", return_value=client):
        record_gate_rejections("src", "layer_x", [(3, "why", "span")])
    client.table.assert_called_with("corpus_gate_rejections")
    assert rows == [
        {
            "source_url": "src",
            "gate_layer": "layer_x",
            "gate_verdict": "rejected",
            "reason": "why",
            "gate_reason": "why",
            "matched_span": "span",
            "chunk_index": 3,
        }
    ]


def test_ledger_write_failure_raises_and_counts():
    """A ledger outage must surface (never a silent audit loss) and bump the failure metric."""
    from app.metrics import CORPUS_GATE_REJECTIONS_PERSIST_FAILED_TOTAL as failed

    before = failed._value.get()
    client = MagicMock()
    client.table.return_value.insert.return_value.execute.side_effect = RuntimeError("db down")
    with patch("app.telemetry_db._get_client", return_value=client):
        with pytest.raises(RejectionLedgerPersistenceError):
            record_gate_rejections("src", "layer_x", [(None, "r", "")])
    assert failed._value.get() == before + 1
    # No client at all (telemetry disabled) is the same fail-closed outcome.
    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            record_gate_rejections("src", "layer_x", [(None, "r", "")])


def test_chokepoint_ledger_failure_raises():
    """services/qdrant/indexer.py used to log-and-continue; it now raises (X40)."""
    indexer = QdrantIndexer.__new__(QdrantIndexer)
    indexer._client = MagicMock()
    indexer._collection = "governed_corpus"
    indexer._utils = QdrantUtils()
    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            indexer.upsert_chunks(
                texts=[_ARTIFACT],
                vectors=[[0.1] * 8],
                metadatas=[{"source_url": "https://e.org/x", "chunk_index": 0}],
            )
    indexer._client.upsert.assert_not_called()


def test_video_pipeline_rejection_is_recorded_and_ledger_failure_raises():
    from ingest.video_pipeline import VideoPipeline

    pipe = VideoPipeline.__new__(VideoPipeline)
    client, rows = _ledger()
    with patch("app.telemetry_db._get_client", return_value=client):
        written, ids = asyncio.run(pipe._upsert_chunks([_ARTIFACT], "talk.mp4"))
    assert (written, ids) == (0, [])
    assert [r["gate_layer"] for r in rows] == ["video_pipeline"]
    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(pipe._upsert_chunks([_ARTIFACT], "talk.mp4"))


def test_social_media_blocked_url_is_recorded():
    from ingest.social_media_loader import ingest_social_media

    client, rows = _ledger()
    with patch("app.telemetry_db._get_client", return_value=client):
        out = asyncio.run(ingest_social_media("file:///etc/passwd"))
    assert out["text"] == ""
    assert rows[0]["gate_layer"] == "social_media_loader"
    assert rows[0]["reason"].startswith("url_blocked:")
    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(ingest_social_media("file:///etc/passwd"))


def test_web_scraper_private_ip_rejection_is_recorded():
    from ingest import web_scraper

    client, rows = _ledger()
    with (
        patch("ingestion.web_ingest_pipeline._require_isolated_egress", return_value="http://gw"),
        patch.object(web_scraper, "_validate_gateway_target_url", return_value="u"),
        patch("app.telemetry_db._get_client", return_value=client),
    ):
        with pytest.raises(ValueError, match="private"):
            asyncio.run(
                web_scraper.scrape_and_clean_web_article("https://a.test", lambda _u: False)
            )
    assert [(r["gate_layer"], r["reason"]) for r in rows] == [
        ("web_scraper", "private_or_prohibited_ip")
    ]
    with (
        patch("ingestion.web_ingest_pipeline._require_isolated_egress", return_value="http://gw"),
        patch.object(web_scraper, "_validate_gateway_target_url", return_value="u"),
        patch("app.telemetry_db._get_client", return_value=None),
    ):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(
                web_scraper.scrape_and_clean_web_article("https://a.test", lambda _u: False)
            )


def test_audio_transcriber_non_public_url_is_recorded():
    from ingest import audio_transcriber

    client, rows = _ledger()
    with (
        patch.object(audio_transcriber, "is_safe_public_url", return_value=False),
        patch("app.telemetry_db._get_client", return_value=client),
    ):
        with pytest.raises(ValueError, match="non-public"):
            asyncio.run(audio_transcriber.transcribe_and_preprocess_audio("http://10.0.0.1/a.mp3"))
    assert [(r["gate_layer"], r["reason"]) for r in rows] == [
        ("audio_transcriber", "non_public_url")
    ]
    with (
        patch.object(audio_transcriber, "is_safe_public_url", return_value=False),
        patch("app.telemetry_db._get_client", return_value=None),
    ):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(audio_transcriber.transcribe_and_preprocess_audio("http://10.0.0.1/a.mp3"))


def _contextual_engine(unit):
    from ingest.contextual_reingest import ContextualReingestEngine

    eng = ContextualReingestEngine.__new__(ContextualReingestEngine)
    eng._state = {}
    eng._target_collection = "t"
    eng._save_state = lambda: None
    eng._section_groups = lambda payloads: [("k", payloads)]
    target = MagicMock()
    target.check_source_exists.return_value = False
    eng._target_service = lambda: target
    eng._ingest_unit = unit
    return eng


def test_contextual_reingest_failed_section_is_recorded():
    async def failing_unit(*_a):
        raise ValueError("coverage collapsed")

    client, rows = _ledger()
    eng = _contextual_engine(failing_unit)
    with patch("app.telemetry_db._get_client", return_value=client):
        assert asyncio.run(eng._reingest_source("src", [{}])) == 0
    assert rows[0]["gate_layer"] == "contextual_reingest"
    assert rows[0]["reason"].startswith("section_failed:")
    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(_contextual_engine(failing_unit)._reingest_source("src", [{}]))


def test_book_ingest_rejection_is_recorded(tmp_path):
    import json

    from ingest import book_ingest

    book = tmp_path / "b.json"
    book.write_text(json.dumps({"structure": [{"title": "t", "content": _ARTIFACT}]}))
    flat = [{"text": _ARTIFACT, "metadata": {}}]
    client, rows = _ledger()
    with (
        patch.object(book_ingest, "flatten_book_structure", return_value=flat),
        patch("services.qdrant_service.QdrantService"),
        patch("services.embedding_service.get_embedding_service"),
        patch("app.dependencies.get_container"),
        patch("app.telemetry_db.log_ingestion_run"),
        patch("app.telemetry_db._get_client", return_value=client),
    ):
        # Nothing passes the gate, so the run still fails loudly; the ledger row must exist.
        with pytest.raises(ValueError, match="no chunks passed"):
            asyncio.run(book_ingest.ingest_book(str(book), "c"))
    assert [r["gate_layer"] for r in rows] == ["book_ingest"]


def test_contextual_reingest_chunk_gate_rejection_is_recorded_and_fails_closed():
    from ingest.contextual_reingest import ContextualReingestEngine

    eng = ContextualReingestEngine.__new__(ContextualReingestEngine)
    eng._corpus_id = "c1"
    eng._target_collection = "t1"
    eng._reconstruct_full_text = lambda payloads: "Living in a beautiful state transforms life."
    eng._correct_full_text = lambda text, *_a, **_kw: asyncio.sleep(0, result=text)
    eng._assert_coverage = lambda *_a, **_kw: None
    eng._rechunk = lambda text, _p: [text]
    eng._dedup_raw_chunks = lambda chunks: chunks
    eng._contextualize = lambda _full, _raw, _label: asyncio.sleep(0, result=[_ARTIFACT])
    eng._embedding = MagicMock()
    eng._embedding.encode_batch.return_value = {"dense": [[0.1] * 4], "sparse": [None]}

    client, rows = _ledger()
    with patch("app.telemetry_db._get_client", return_value=client):
        chunks, _metas, _dense, _sparse = asyncio.run(
            eng._ingest_unit("https://youtube.com/watch?v=x1", [{"text": "x"}], "unit")
        )
    assert chunks == []
    assert [r["gate_layer"] for r in rows] == ["contextual_reingest"]

    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(eng._ingest_unit("https://youtube.com/watch?v=x1", [{"text": "x"}], "unit"))


def test_pipeline_embed_and_index_artifact_rejection_is_recorded():
    from ingest.pipeline import EmbedIndexConfig, IngestionPipeline

    pipe = IngestionPipeline.__new__(IngestionPipeline)
    pipe._qdrant = MagicMock()
    pipe._embedder = MagicMock()

    client, rows = _ledger()
    cfg = EmbedIndexConfig(
        chunks=[_ARTIFACT], source_url="https://example.org/v", title="t", content_type="video"
    )
    with patch("app.telemetry_db._get_client", return_value=client):
        assert pipe._embed_and_index(cfg) == 0
    assert [r["gate_layer"] for r in rows] == ["pipeline_artifact_gate"]

    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            pipe._embed_and_index(cfg)


def test_video_pipeline_no_chunks_and_audio_transcriber_coverage_record_rejections(tmp_path):
    from unittest.mock import AsyncMock

    from ingest import audio_transcriber
    from ingest.video_pipeline import VideoPipeline

    video_file = tmp_path / "talk.mp4"
    video_file.write_bytes(b"fake")
    audio_file = tmp_path / "talk.wav"
    audio_file.write_bytes(b"fake")

    pipe = VideoPipeline.__new__(VideoPipeline)
    pipe._probe_duration = AsyncMock(return_value=10.0)
    pipe._transcribe_with_segments = AsyncMock(return_value=("x" * 60, []))
    pipe._chunk_text_with_version = lambda _t: ([], "recursive_v1:1000/100")

    client, rows = _ledger()
    with patch("app.telemetry_db._get_client", return_value=client):
        res = asyncio.run(pipe.ingest_video(str(video_file), audio_path=str(audio_file)))
    assert res.status == "no_chunks"
    assert [(r["gate_layer"], r["reason"]) for r in rows] == [("video_pipeline", "no_chunks")]

    with patch("app.telemetry_db._get_client", return_value=None):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(pipe.ingest_video(str(video_file), audio_path=str(audio_file)))

    # audio_transcriber coverage rejection
    client2, rows2 = _ledger()
    with (
        patch("ingest.audio_guard.validate_audio_pcm"),
        patch.object(audio_transcriber, "compress_audio_to_mono", return_value=audio_file),
        patch.object(
            audio_transcriber,
            "_transcribe_chunks",
            AsyncMock(side_effect=RuntimeError("coverage 20%")),
        ),
        patch("app.telemetry_db._get_client", return_value=client2),
    ):
        with pytest.raises(RuntimeError, match="coverage"):
            asyncio.run(audio_transcriber.transcribe_and_preprocess_audio(str(audio_file)))
    assert [(r["gate_layer"], r["reason"]) for r in rows2] == [
        ("audio_transcriber", "chunk_coverage_below_floor")
    ]


def test_book_ingest_ledger_write_failure_raises_not_logged(tmp_path):
    import json

    from ingest import book_ingest

    book = tmp_path / "b.json"
    book.write_text(json.dumps({"structure": [{"title": "t", "content": _ARTIFACT}]}))
    flat = [{"text": _ARTIFACT, "metadata": {}}]
    with (
        patch.object(book_ingest, "flatten_book_structure", return_value=flat),
        patch("services.qdrant_service.QdrantService"),
        patch("services.embedding_service.get_embedding_service"),
        patch("app.dependencies.get_container"),
        patch("app.telemetry_db.log_ingestion_run"),
        patch("app.telemetry_db._get_client", return_value=None),
    ):
        with pytest.raises(RejectionLedgerPersistenceError):
            asyncio.run(book_ingest.ingest_book(str(book), "c"))
