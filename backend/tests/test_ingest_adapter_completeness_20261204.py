"""Ingestion adapter completeness tests (GOAL_ACCEPTANCE_AUDIT §26.4.2, §26.4.4, §26.4.5).

What is REAL here: the pipeline/adapter control flow under test (`_ingest_playlist`,
`ingest_raw_text`, `ingest_book`, `FederatedDataSourceIngestionEngine`) and the
JSON-file `IngestionCheckpoint` backend, which is written to and re-read from disk
across "worker restarts" (new checkpoint instances over the same file).

What is FIXTURE-BACKED: Qdrant, embedder, LLM, LightRAG, Redis/Supabase, YouTube
transcript fetching and the source-release registry are in-process stubs. This
proves the status/retry/versioning contract of the adapters, NOT cross-process
behaviour against real stores; the Docker/Celery runners cover that separately.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest

from ingest.federated_engine import FederatedDataSourceIngestionEngine
from ingest.handlers.checkpoint import IngestionCheckpoint
from ingest.pipeline import IngestionPipeline

# --------------------------------------------------------------------------- helpers


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """Pipeline whose checkpoint is the real JSON backend in tmp_path (durable on disk).

    Why: the retry/idempotency claim is only meaningful if state survives a new
    checkpoint instance, so we bind every `IngestionCheckpoint()` the pipeline makes
    to one file and force the Redis/Supabase tiers off.
    """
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

    qdrant = MagicMock()
    qdrant.check_source_exists = MagicMock(return_value=False)
    qdrant.backup_source = MagicMock(return_value=True)
    qdrant.upsert_chunks = MagicMock(return_value=1)
    p = IngestionPipeline(qdrant, MagicMock(), MagicMock())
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


def _patch_playlist(monkeypatch, videos, fetch):
    monkeypatch.setattr("ingest.pipeline.get_playlist_video_urls", lambda url: videos)
    monkeypatch.setattr("ingest.pipeline.fetch_transcripts_concurrent", fetch)


# ------------------------------------------------ 26.4.5 legacy playlist batch status


@pytest.mark.asyncio
async def test_playlist_all_members_indexed_is_success(pipeline, monkeypatch):
    """Control: a fully indexed batch is the only case that may say success."""
    vids = _videos("aaaaaaaaaaa", "bbbbbbbbbbb")
    fetch = AsyncMock(return_value=[{"text": "text one"}, {"text": "text two"}])
    _patch_playlist(monkeypatch, vids, fetch)

    result = await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")

    assert result["status"] == "success"
    assert result["videos_processed"] == 2 and result["videos_failed"] == 0


@pytest.mark.asyncio
async def test_playlist_one_member_failing_is_partial_not_success(pipeline, monkeypatch):
    """Why: previously one failed member still returned status=success (§26.4.5)."""
    vids = _videos("aaaaaaaaaaa", "bbbbbbbbbbb")
    fetch = AsyncMock(return_value=[{"text": "text one"}, {"text": "", "error": "no captions"}])
    _patch_playlist(monkeypatch, vids, fetch)

    result = await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")

    assert result["status"] == "partial"
    assert result["videos_processed"] == 1 and result["videos_failed"] == 1
    assert "1 failed" in result["message"]


@pytest.mark.asyncio
async def test_playlist_all_members_failing_is_error(pipeline, monkeypatch):
    """Why: 'error' makes ingest_tasks raise the job instead of marking it completed."""
    vids = _videos("aaaaaaaaaaa")
    fetch = AsyncMock(return_value=[{"text": "", "error": "blocked"}])
    _patch_playlist(monkeypatch, vids, fetch)

    result = await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")

    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_playlist_member_with_no_chunks_is_a_failure_not_a_skip(pipeline, monkeypatch):
    """Why: `if not chunks: continue` silently dropped the member from the report."""
    vids = _videos("aaaaaaaaaaa", "bbbbbbbbbbb")
    fetch = AsyncMock(return_value=[{"text": "text one"}, {"text": "text two"}])
    _patch_playlist(monkeypatch, vids, fetch)
    pipeline._split_text = MagicMock(side_effect=[["chunk"], []])

    result = await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")

    assert result["status"] == "partial"
    assert result["errors"] == [{"url": vids[1]["url"], "error": "No chunks produced"}]


# ------------------------------------------- 26.4.2 durable checkpoints, idempotent retry


@pytest.mark.asyncio
async def test_playlist_retry_after_partial_only_reprocesses_the_failed_member(
    pipeline, monkeypatch
):
    """Run 1 partial -> run 2 retries only the failed member -> run 3 does no work.

    Checkpoints are re-read from the on-disk JSON by a fresh instance each time,
    so this also proves the state is durable rather than held in memory.
    """
    vids = _videos("aaaaaaaaaaa", "bbbbbbbbbbb")
    fetch1 = AsyncMock(return_value=[{"text": "text one"}, {"text": "", "error": "flaky"}])
    _patch_playlist(monkeypatch, vids, fetch1)
    first = await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")
    assert first["status"] == "partial"
    assert pipeline._ckpt_file.exists()

    fetch2 = AsyncMock(return_value=[{"text": "text two"}])
    _patch_playlist(monkeypatch, vids, fetch2)
    second = await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")
    assert second["status"] == "success"
    # Only the member that failed is fetched again.
    assert [v["url"] for v in fetch2.await_args.args[0]] == [vids[1]["url"]]

    fetch3 = AsyncMock()
    _patch_playlist(monkeypatch, vids, fetch3)
    third = await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")
    assert third["message"] == "All videos already processed"
    fetch3.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_member_is_never_checkpointed(pipeline, monkeypatch):
    """Why: a checkpoint for a failed member would make retry skip it forever."""
    vids = _videos("aaaaaaaaaaa")
    _patch_playlist(monkeypatch, vids, AsyncMock(return_value=[{"text": "", "error": "x"}]))

    await pipeline._ingest_playlist("https://youtube.com/playlist?list=PL1")

    # A1 (2026-12-10): a durable failed-source ledger row now lives in the same file, so
    # "the id is absent from the file" is no longer the invariant. The invariant is that
    # the source does not read as processed (ledger rows carry status="failed").
    fresh = IngestionCheckpoint(filepath=str(pipeline._ckpt_file))
    assert not pipeline._checkpoint_is_processed(fresh, vids[0]["url"])
    assert not fresh.is_processed(f"failed_source:{pipeline._corpus_id}:aaaaaaaaaaa")


# ------------------------------------------------------ 26.4.5 book adapter status


def _book_json(tmp_path):
    import json

    path = tmp_path / "book.json"
    path.write_text(
        json.dumps(
            {
                "structure": [
                    {
                        "title": "One",
                        "node_id": "n1",
                        "start_index": 1,
                        "end_index": 2,
                        "text": "Life is a movement in relationship. Connection matters.",
                    },
                    {
                        "title": "Two",
                        "node_id": "n2",
                        "start_index": 3,
                        "end_index": 4,
                        "text": "Inner peace is the presence of stillness within us.",
                    },
                ]
            }
        )
    )
    return str(path)


async def _run_book(tmp_path, select_clean):
    """Run ingest_book with every external store stubbed (fixture-backed)."""
    from ingest import book_ingest

    qdrant = MagicMock()
    emb = MagicMock()
    emb.encode_batch = MagicMock(
        side_effect=lambda texts: {"dense": [[0.1]] * len(texts), "sparse": [None] * len(texts)}
    )
    container = MagicMock()
    container.lightrag = None
    fake_okf = types.SimpleNamespace(extract_okf=AsyncMock())
    with (
        patch("services.qdrant_service.QdrantService", return_value=qdrant),
        patch("services.embedding_service.get_embedding_service", return_value=emb),
        patch("services.text_quality_filter.select_clean", side_effect=select_clean),
        patch("app.dependencies.get_container", return_value=container),
        patch("app.telemetry_db.log_ingestion_run", new=AsyncMock()),
        # Gate drops are now written to the X40 ledger (row 26.4.5); give it a stub client.
        patch("app.telemetry_db._get_client", return_value=MagicMock()),
        patch.dict(sys.modules, {"scripts.extract_okf_from_stores": fake_okf}),
    ):
        # Awaited INSIDE the patch block: returning the bare coroutine let the patches
        # exit first and the test hit real Qdrant/LightRAG.
        return await book_ingest.ingest_book(_book_json(tmp_path), "test_collection")


@pytest.mark.asyncio
async def test_book_ingest_reports_success_when_every_chunk_indexed(tmp_path):
    result = await _run_book(tmp_path, lambda texts: (list(range(len(texts))), []))
    assert result["status"] == "success"
    assert result["chunks_dropped"] == 0 and result["chunks_indexed"] > 0


@pytest.mark.asyncio
async def test_book_ingest_quality_gate_drop_stays_success_with_true_count(tmp_path):
    """Why: chunks_indexed used to be len(chunks) even when the gate dropped some. Gate drops
    are intended (L-INGEST-1), so status stays success; the drop is reported, not failed."""
    result = await _run_book(
        tmp_path,
        lambda texts: (
            (list(range(1, len(texts))), [(0, "artifact", "preview")])
            if len(texts) > 1
            else (list(range(len(texts))), [])
        ),
    )
    assert result["status"] == "success"
    assert result["chunks_dropped"] >= 1
    assert result["chunks_indexed"] > 0


@pytest.mark.asyncio
async def test_book_ingest_with_nothing_indexed_raises(tmp_path):
    """Why: a book where every chunk is rejected must fail the job, not return counts of 0."""
    with pytest.raises(ValueError, match="no chunks passed the quality gate"):
        await _run_book(
            tmp_path, lambda texts: ([], [(i, "artifact", "preview") for i in range(len(texts))])
        )


# ------------------------------------------------- 26.4.5 federated engine status


def _engine(upsert_return=None, sink=True):
    qdrant = MagicMock()
    qdrant.upsert_chunks.return_value = upsert_return
    # Why: the engine embeds chunks itself now, so a sink-bearing engine needs an embedder.
    return FederatedDataSourceIngestionEngine(
        qdrant_service=qdrant if sink else None,
        embedder=MagicMock(encode=lambda texts: [[0.0]] * len(texts)),
    )


def test_federated_without_a_qdrant_sink_raises_instead_of_reporting_success(tmp_path):
    """Why: no sink used to give status=success with written_qdrant=0."""
    src = tmp_path / "a.md"
    src.write_text("# T\nSpiritual realization content.")
    with pytest.raises(RuntimeError, match="no Qdrant sink"):
        _engine(sink=False).ingest_source("okf_staging", str(src))


def test_federated_short_write_is_partial(tmp_path):
    src = tmp_path / "a.md"
    src.write_text("# T\nSpiritual realization content.")
    result = _engine(upsert_return=0).ingest_source("okf_staging", str(src))
    assert result["status"] == "partial"


def test_federated_full_write_is_success(tmp_path):
    src = tmp_path / "a.md"
    src.write_text("# T\nSpiritual realization content.")
    result = _engine(upsert_return=1).ingest_source("okf_staging", str(src))
    assert result["status"] == "success" and result["written_qdrant"] == 1


# --------------------------------- 26.4.4 document/raw-text adapter version propagation


class _FakeRegistry:
    """Stub of the source-release registry: same identity, new checksum -> next version.

    Fixture-backed on purpose: the real registry is a Postgres RPC, covered elsewhere.
    """

    enabled = True

    def __init__(self):
        self.releases: dict[str, tuple[str, int]] = {}
        self.calls: list[tuple[str, str]] = []

    def register_source(self, *, corpus_id, source_url, source_identity, content_checksum):
        self.calls.append((source_identity, content_checksum))
        checksum, version = self.releases.get(source_identity, (None, 0))
        if checksum != content_checksum:
            version += 1
        self.releases[source_identity] = (content_checksum, version)
        return types.SimpleNamespace(release_version=version)

    def get_active_version(self, *, corpus_id, source_identity, fallback_version):
        return self.releases.get(source_identity, (None, fallback_version))[1]


def test_corrected_document_text_registers_a_new_version_under_the_same_identity(pipeline):
    """A correction (changed text, same URL) must become version 2 of ONE identity.

    And its checkpoint key must differ from v1's so the corrected text is re-indexed,
    while re-submitting identical text keeps the same key and is skipped.
    """
    pipeline._release_registry = _FakeRegistry()
    url = "https://example.org/doc"

    v1, sum1 = pipeline._register_or_resolve_source_release(source_url=url, normalized_text="old")
    key1 = pipeline._checkpoint_key(sum1, v1)
    again, sum1b = pipeline._register_or_resolve_source_release(
        source_url=url, normalized_text="old"
    )
    v2, sum2 = pipeline._register_or_resolve_source_release(
        source_url=url, normalized_text="corrected"
    )
    key2 = pipeline._checkpoint_key(sum2, v2)

    identities = {call[0] for call in pipeline._release_registry.calls}
    assert identities == {url}  # one identity across revisions
    assert (v1, again, v2) == (1, 1, 2)
    assert key1 != key2  # corrected text is not satisfied by v1's checkpoint
    assert pipeline._checkpoint_key(sum1b, again) == key1  # identical text still dedupes


@pytest.mark.asyncio
async def test_ingest_raw_text_reindexes_corrected_text_and_skips_unchanged(pipeline):
    """End-to-end through ingest_raw_text: v1 indexed, replay skipped, correction -> v2."""
    pipeline._release_registry = _FakeRegistry()
    pipeline._split_text = MagicMock(return_value=["chunk text long enough to keep"])
    url = "https://example.org/doc"

    async def ingest(text):
        return await pipeline.ingest_raw_text(
            text=text, source_url=url, title="Doc", content_type="migration"
        )

    first = await ingest("The original doctrine text with enough words to pass gates.")
    replay = await ingest("The original doctrine text with enough words to pass gates.")
    corrected = await ingest("The corrected doctrine text with enough words to pass gates.")

    assert first["status"] == "success"
    assert replay["message"] == "Content already processed. Skipped."
    assert corrected["status"] == "success" and corrected.get("message") is None
    versions = [c.args[0].source_version for c in pipeline._embed_and_index.call_args_list]
    assert versions == [1, 2]


# ----------- 26.4.5 federated engine must call the REAL upsert_chunks signature


def test_federated_engine_matches_real_qdrant_upsert_signature(tmp_path):
    """Why: MagicMock accepts any call, which hid a TypeError against the real service.

    create_autospec enforces upsert_chunks(texts, vectors, metadatas, ...), so a call
    with the old single-argument shape fails here.
    """
    from services.qdrant_service import QdrantService

    qdrant = create_autospec(QdrantService, instance=True)
    qdrant.upsert_chunks.return_value = 1
    embedder = MagicMock(encode=MagicMock(return_value=[[0.1, 0.2]]))
    src = tmp_path / "a.md"
    src.write_text("# T\nSpiritual realization content.")

    result = FederatedDataSourceIngestionEngine(
        qdrant_service=qdrant, embedder=embedder
    ).ingest_source("okf_staging", str(src))

    texts, vectors, metadatas = qdrant.upsert_chunks.call_args.args
    assert result["status"] == "success"
    assert len(texts) == len(vectors) == len(metadatas) == 1
    # X40: a local markdown path has no curated-register identity, so it is stamped
    # ``unverified`` (retrieval excludes it), not a hard-coded ``licensed``.
    assert metadatas[0]["domain_rights_status"] == "unverified"


def test_federated_without_embedder_raises(tmp_path):
    src = tmp_path / "a.md"
    src.write_text("# T\nSpiritual realization content.")
    engine = FederatedDataSourceIngestionEngine(qdrant_service=MagicMock())
    with pytest.raises(RuntimeError, match="no embedder"):
        engine.ingest_source("okf_staging", str(src))
