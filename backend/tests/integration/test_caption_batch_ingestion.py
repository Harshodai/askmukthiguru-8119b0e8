"""Exercise the ordinary batch ingest entry point against disposable PostgreSQL."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from postgrest import SyncPostgrestClient
from postgrest.exceptions import APIError

from app import telemetry_db
from app.config import settings
from ingest import pipeline as pipeline_module
from ingest import youtube_loader
from ingest.pipeline import IngestionPipeline, SafeIngestionAbort
from services.evidence_governance import EvidenceGovernanceStore


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.environ.get("EDITORIAL_DISPOSABLE_POSTGREST") != "1",
    reason="Requires the disposable PostgreSQL/PostgREST fixture",
)
async def test_batch_ingestion_registers_exact_timed_captions_for_review(monkeypatch):
    tenant, corpus = "caption-batch-tenant", "caption-batch-fixture"
    original_video, untimed_video = uuid4().hex[:11], uuid4().hex[:11]
    source_url = f"https://www.youtube.com/watch?v={original_video}"
    playlist_url = "https://www.youtube.com/playlist?list=PL12345678901234567890"
    cues = [
        {"start_time_ms": 172, "end_time_ms": 950, "text": "Attention begins."},
        {"start_time_ms": 1400, "end_time_ms": 2315, "text": "Observe directly."},
    ]

    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.setattr(telemetry_db, "log_ingestion_run", AsyncMock())
    monkeypatch.setattr(
        pipeline_module,
        "get_playlist_video_urls",
        lambda _: [
            {"url": source_url, "title": "Synthetic caption source"},
            {"url": f"https://www.youtube.com/watch?v={untimed_video}"},
        ],
    )
    monkeypatch.setattr(
        youtube_loader,
        "fetch_timed_youtube_captions",
        lambda video_id, **_: ("en", cues) if video_id == original_video else ("", []),
    )
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = corpus
    legacy = AsyncMock(side_effect=AssertionError("The governed batch cannot enter legacy ingest"))
    monkeypatch.setattr(pipeline, "_ingest_playlist", legacy)
    monkeypatch.setattr(pipeline, "_ingest_video", legacy)
    monkeypatch.setattr(pipeline, "_ingest_video_enhanced", legacy)

    with SyncPostgrestClient("http://editorial-integration-rest:3000") as db:
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)

        with pytest.raises(SafeIngestionAbort, match="requires an explicit tenant"):
            await pipeline.ingest_url(source_url)

        async def ingest():
            result = await pipeline.ingest_url(playlist_url, tenant_id=tenant)
            assert result["status"] == "success"
            assert result["processed"] == 1 and result["chunks_indexed"] == 0
            assert [row["status"] for row in result["results"]] == ["success", "rejected"]
            return result["results"][0]["release_id"]

        release = await ingest()
        assert await ingest() == release
        single = await pipeline.ingest_url(source_url, tenant_id=tenant)
        assert single["release_id"] == release
        [span] = (
            db.table("canonical_evidence")
            .select("evidence_id,original_text,start_time_ms,end_time_ms,provenance,source_version")
            .eq("release_id", release)
            .execute()
            .data
        )
        assert span["original_text"] == "Attention begins. Observe directly."
        assert span["start_time_ms"] == 172 and span["end_time_ms"] == 2315
        assert span["source_version"] == "1"
        assert span["provenance"]["caption_cues"] == cues
        rejected_rows = (
            db.table("corpus_gate_rejections")
            .select("reason,gate_layer,chunk_index")
            .eq("source_url", f"https://www.youtube.com/watch?v={untimed_video}")
            .execute()
            .data
        )
        assert (
            rejected_rows
            == [
                {
                    "reason": "timed_caption_intake:missing_timed_source_captions",
                    "gate_layer": "quality_gate_tier_1",
                    "chunk_index": None,
                }
            ]
            * 2
        )
        store = EvidenceGovernanceStore(db)
        assert store.resolve([span["evidence_id"]], tenant_id=tenant, corpus_id=corpus) == {}
        with pytest.raises(APIError, match="tenant identity differs"):
            await pipeline.ingest_url(playlist_url, tenant_id="caption-batch-other-tenant")

        cues[1] = {**cues[1], "start_time_ms": 1500}
        correction = await ingest()
        assert correction != release
        [revised] = (
            db.table("canonical_evidence")
            .select("evidence_id,source_version,provenance")
            .eq("release_id", correction)
            .execute()
            .data
        )
        assert revised["evidence_id"] != span["evidence_id"]
        assert revised["source_version"] == "2"
        assert revised["provenance"]["caption_cues"] == cues
        assert (
            store.get_original(span["evidence_id"])["provenance"]["caption_cues"][1][
                "start_time_ms"
            ]
            == 1400
        )
        store.withdraw(correction, "fixture withdrawal")
        with pytest.raises(APIError, match="withdrawal prevents registration"):
            await ingest()

        cues[1] = {**cues[1], "start_time_ms": False}
        malformed = await pipeline.ingest_url(source_url, tenant_id=tenant)
        assert malformed["status"] == "rejected"
        [malformed_row] = (
            db.table("corpus_gate_rejections")
            .select("reason,gate_layer,chunk_index")
            .eq("source_url", source_url)
            .execute()
            .data
        )
        assert malformed_row == {
            "reason": "timed_caption_intake:malformed_cue_fields",
            "gate_layer": "quality_gate_tier_1",
            "chunk_index": 1,
        }

        def transport_timeout(*args, **kwargs):
            raise TimeoutError("Synthetic caption transport timeout")

        monkeypatch.setattr(youtube_loader, "fetch_timed_youtube_captions", transport_timeout)
        with pytest.raises(TimeoutError, match="Synthetic caption transport timeout"):
            await pipeline.ingest_url(source_url, tenant_id=tenant)
        assert (
            len(
                db.table("corpus_gate_rejections")
                .select("id")
                .eq("source_url", source_url)
                .execute()
                .data
            )
            == 1
        )
