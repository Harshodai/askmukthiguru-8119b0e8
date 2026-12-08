"""Unit tests for source-backed caption timing intake and canonical provenance forwarding."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from domain.evidence_contract import CanonicalEvidenceRecord, SourceType
from ingest.caption_timing_intake import (
    CaptionTimingIntakeError,
    attach_grounded_caption_cues,
    parse_caption_timestamp_ms,
    parse_timed_cues_srt,
    parse_timed_cues_vtt,
    register_timed_caption_source,
)
from ingest.youtube_loader import fetch_timed_youtube_captions
from services.editorial.media_captions import build_caption_bundle
from services.evidence_governance import EvidenceGovernanceStore


def test_source_loader_preserves_manual_caption_timing(monkeypatch):
    from ingest import youtube_loader

    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", lambda: None)

    track = Mock(language_code="en")
    track.fetch.return_value = [
        SimpleNamespace(start=0.172, duration=0.778, text="Attention begins."),
        SimpleNamespace(start=1.4, duration=0.915, text="Observe directly."),
    ]
    listing = Mock()
    listing.find_manually_created_transcript.return_value = track
    api = Mock()
    api.list.return_value = listing
    monkeypatch.setattr(youtube_loader, "_apply_proxy", lambda: None)
    # Since M2 the loader builds the client through the egress gateway builder, which
    # refuses when no gateway is configured; stub the builder (unit test, not egress proof).
    monkeypatch.setattr(youtube_loader, "_build_youtube_transcript_api", lambda *_a, **_k: api)

    language, actual = fetch_timed_youtube_captions("synthetic01", allow_auto=False)

    assert language == "en"
    assert actual == [
        {"start_time_ms": 172, "end_time_ms": 950, "text": "Attention begins."},
        {"start_time_ms": 1400, "end_time_ms": 2315, "text": "Observe directly."},
    ]
    listing.find_generated_transcript.assert_not_called()


@pytest.mark.parametrize(
    ("snippet", "reason", "expected_start", "expected_end"),
    [
        (
            SimpleNamespace(start=1.2345, duration=float("nan"), text="Valid words."),
            "invalid_cue_timing",
            1235,
            None,
        ),
        (
            SimpleNamespace(start=1.2345, duration=0.7655, text=None),
            "invalid_cue_text",
            1235,
            2000,
        ),
    ],
)
def test_source_loader_rejections_keep_recoverable_rounded_coordinates(
    monkeypatch, snippet, reason, expected_start, expected_end
):
    from ingest import youtube_loader

    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", lambda: None)

    track = Mock(language_code="en")
    track.fetch.return_value = [snippet]
    listing = Mock()
    listing.find_manually_created_transcript.return_value = track
    api = Mock()
    api.list.return_value = listing
    monkeypatch.setattr(youtube_loader, "_apply_proxy", lambda: None)
    # Since M2 the loader builds the client through the egress gateway builder, which
    # refuses when no gateway is configured; stub the builder (unit test, not egress proof).
    monkeypatch.setattr(youtube_loader, "_build_youtube_transcript_api", lambda *_a, **_k: api)

    with pytest.raises(CaptionTimingIntakeError) as exc:
        fetch_timed_youtube_captions("synthetic01", allow_auto=False)

    assert exc.value.reasons == [reason]
    assert exc.value.cue_index == 0
    assert exc.value.cue_start_time_ms == expected_start
    assert exc.value.cue_end_time_ms == expected_end


def _span(
    *,
    evidence_id: str = "ev-cap-1",
    text: str = "Observe without division and inner noise settles.",
    start_time_ms: int | None = 200,
    end_time_ms: int | None = 2200,
) -> CanonicalEvidenceRecord:
    return CanonicalEvidenceRecord(
        evidence_id=evidence_id,
        source_id="src-cap-1",
        source_type=SourceType.VIDEO,
        source_title="Synthetic Stillness Clip",
        canonical_uri="https://example.invalid/video-1",
        original_text=text,
        start_time_ms=start_time_ms,
        end_time_ms=end_time_ms,
        source_version="1",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


def test_parse_vtt_and_srt_preserve_exact_ms_and_text() -> None:
    vtt = (
        "WEBVTT\n\n"
        "1\n"
        "00:00:00.250 --> 00:00:00.750\n"
        "<v preethaji>Observe without division</v>\n\n"
        "00:00:00.750 --> 00:00:01.250\n"
        "and inner noise settles.\n"
    )
    assert parse_timed_cues_vtt(vtt) == [
        {"start_time_ms": 250, "end_time_ms": 750, "text": "Observe without division"},
        {"start_time_ms": 750, "end_time_ms": 1250, "text": "and inner noise settles."},
    ]

    srt = (
        "1\n"
        "00:00:00,500 --> 00:00:01,100\n"
        "Rest as the witness\n\n"
        "2\n"
        "00:00:01,100 --> 00:00:02,000\n"
        "and stillness deepens.\n"
    )
    assert parse_timed_cues_srt(srt) == [
        {"start_time_ms": 500, "end_time_ms": 1100, "text": "Rest as the witness"},
        {"start_time_ms": 1100, "end_time_ms": 2000, "text": "and stillness deepens."},
    ]


@pytest.mark.parametrize(
    ("raw", "fmt"),
    [
        ("00:61:00.000", "vtt"),
        ("-00:00:01.000", "vtt"),
        ("00:00:01", "vtt"),
        ("00:00:01.50", "vtt"),
        ("00:00:01.500", "srt"),
        ("not-a-timestamp", "vtt"),
    ],
)
def test_parse_caption_timestamp_rejects_malformed(raw: str, fmt: str) -> None:
    with pytest.raises(CaptionTimingIntakeError):
        parse_caption_timestamp_ms(raw, fmt=fmt)


def test_parse_vtt_rejects_missing_timing_inverted_and_empty_text() -> None:
    with pytest.raises(CaptionTimingIntakeError, match="missing timing"):
        parse_timed_cues_vtt("WEBVTT\n\nCue without timing line\n")

    with pytest.raises(CaptionTimingIntakeError, match="must exceed"):
        parse_timed_cues_vtt("WEBVTT\n\n00:00:01.000 --> 00:00:01.000\nSame timestamp\n")

    with pytest.raises(CaptionTimingIntakeError, match="empty caption text"):
        parse_timed_cues_vtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v preethaji></v>\n")


@pytest.mark.asyncio
async def test_live_timed_intake_persists_rejection_coordinates_and_reason(monkeypatch) -> None:
    from app import telemetry_db
    from ingest import youtube_loader
    from ingest.pipeline import IngestionPipeline

    client = Mock()
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)

    def reject_caption_fetch(*_args, **_kwargs):
        raise CaptionTimingIntakeError(
            "Caption cue overlaps its predecessor",
            reasons=["overlapping_or_out_of_order_cue"],
            cue_index=3,
            cue_start_time_ms=900,
            cue_end_time_ms=2315,
        )

    monkeypatch.setattr(youtube_loader, "fetch_timed_youtube_captions", reject_caption_fetch)
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = "fixture-corpus"

    result = await pipeline._ingest_timed_youtube(
        "synthetic01", "fixture-tenant", [], None, allow_auto=False
    )

    assert result["status"] == "rejected"
    client.table.assert_called_once_with("corpus_gate_rejections")
    row = client.table.return_value.insert.call_args.args[0]
    assert row == {
        "source_url": "https://www.youtube.com/watch?v=synthetic01",
        "chunk_index": 3,
        "gate_layer": "quality_gate_tier_1",
        "gate_verdict": "rejected",
        "reason": "timed_caption_intake:overlapping_or_out_of_order_cue",
        "gate_reason": "timed_caption_intake:overlapping_or_out_of_order_cue",
        "source_start_time_ms": 900,
        "source_end_time_ms": 2315,
    }
    client.table.return_value.insert.return_value.execute.assert_called_once_with()


@pytest.mark.asyncio
async def test_timed_intake_does_not_return_rejection_when_ledger_write_fails(monkeypatch) -> None:
    from app import telemetry_db
    from ingest import youtube_loader
    from ingest.pipeline import IngestionPipeline
    from ingest.quality_gate import RejectionLedgerPersistenceError

    client = Mock()
    client.table.return_value.insert.return_value.execute.side_effect = OSError("fixture offline")
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)

    def reject_caption_fetch(*_args, **_kwargs):
        raise CaptionTimingIntakeError(
            "Caption track has no usable cues", reasons=["missing_timed_source_captions"]
        )

    monkeypatch.setattr(youtube_loader, "fetch_timed_youtube_captions", reject_caption_fetch)
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = "fixture-corpus"

    with pytest.raises(RejectionLedgerPersistenceError, match="could not persist"):
        await pipeline._ingest_timed_youtube(
            "synthetic02", "fixture-tenant", [], None, allow_auto=False
        )


@pytest.mark.asyncio
async def test_missing_tenant_is_recorded_before_intake_aborts(monkeypatch) -> None:
    from app import telemetry_db
    from app.config import settings
    from ingest.pipeline import IngestionPipeline, SafeIngestionAbort

    client = Mock()
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = "fixture-corpus"

    with pytest.raises(SafeIngestionAbort, match="explicit tenant"):
        await pipeline._ingest_url_impl("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    row = client.table.return_value.insert.call_args.args[0]
    assert row == {
        "source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "chunk_index": None,
        "gate_layer": "quality_gate_tier_1",
        "gate_verdict": "rejected",
        "reason": "missing_explicit_tenant",
        "gate_reason": "missing_explicit_tenant",
    }


@pytest.mark.asyncio
async def test_missing_tenant_ledger_failure_cannot_become_policy_success(monkeypatch) -> None:
    from app import telemetry_db
    from app.config import settings
    from ingest.pipeline import IngestionPipeline
    from ingest.quality_gate import RejectionLedgerPersistenceError

    client = Mock()
    client.table.return_value.insert.return_value.execute.side_effect = OSError("fixture offline")
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = "fixture-corpus"

    with pytest.raises(RejectionLedgerPersistenceError, match="could not persist"):
        await pipeline._ingest_url_impl("https://www.youtube.com/watch?v=dQw4w9WgXcQ")


@pytest.mark.asyncio
async def test_ordinary_web_ingest_persists_quality_rejection(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from app import telemetry_db
    from ingest import web_scraper
    from ingest.pipeline import IngestionPipeline
    from ingest.quality_gate import QualityResult

    client = Mock()
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)

    async def scraped_article(*_args, **_kwargs):
        return "Synthetic article content rejected by the quality gate."

    monkeypatch.setattr(web_scraper, "scrape_and_clean_web_article", scraped_article)
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = "fixture-corpus"
    pipeline._auditor = SimpleNamespace(
        run=AsyncMock(
            return_value=QualityResult(
                passed=False,
                score=12,
                tier_reached=2,
                reasons=["QUALITY_UNKNOWN: provider echoed source excerpt: private quote text"],
            )
        )
    )

    result = await pipeline._ingest_url_impl("https://example.invalid/rejected-article")

    assert result["status"] == "rejected"
    row = client.table.return_value.insert.call_args.args[0]
    assert row == {
        "source_url": "https://example.invalid/rejected-article",
        "chunk_index": None,
        "gate_layer": "quality_gate_tier_2",
        "gate_verdict": "rejected",
        "reason": "source_quality_rejected",
        "gate_reason": "source_quality_rejected",
    }
    assert "matched_span" not in row


@pytest.mark.asyncio
async def test_ordinary_web_ingest_ledger_failure_returns_error_not_rejection_or_success(
    monkeypatch,
) -> None:
    from unittest.mock import AsyncMock

    from app import telemetry_db
    from ingest import web_scraper
    from ingest.pipeline import IngestionPipeline
    from ingest.quality_gate import QualityResult

    client = Mock()
    client.table.return_value.insert.return_value.execute.side_effect = OSError("fixture offline")
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)
    record_run = AsyncMock()
    monkeypatch.setattr(telemetry_db, "log_ingestion_run", record_run)

    async def scraped_article(*_args, **_kwargs):
        return "Synthetic article content rejected by the quality gate."

    monkeypatch.setattr(web_scraper, "scrape_and_clean_web_article", scraped_article)
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = "fixture-corpus"
    pipeline._auditor = SimpleNamespace(
        run=AsyncMock(
            return_value=QualityResult(
                passed=False,
                score=12,
                tier_reached=2,
                reasons=["high_repetition_ratio"],
            )
        )
    )

    result = await pipeline.ingest_url("https://example.invalid/rejected-article")

    assert result["status"] == "error"
    assert result.get("status") not in ("success", "partial", "rejected")
    assert "could not persist" in result["message"]
    record_run.assert_awaited_once()
    assert record_run.await_args.args[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_rejected_quality_result_without_source_identity_fails_closed() -> None:
    from unittest.mock import AsyncMock

    from ingest.pipeline import IngestionPipeline
    from ingest.quality_gate import QualityResult, RejectionLedgerPersistenceError

    pipeline = object.__new__(IngestionPipeline)
    pipeline._auditor = SimpleNamespace(
        run=AsyncMock(
            return_value=QualityResult(
                passed=False,
                score=10,
                tier_reached=1,
                reasons=["missing_source_identity"],
            )
        )
    )

    with pytest.raises(RejectionLedgerPersistenceError, match="source identity"):
        await pipeline._audit_source_quality("synthetic rejected content", "  ")


def test_attach_grounded_cues_rejects_inconsistent_and_never_invents() -> None:
    span = _span()
    # Out-of-bounds, bool timestamp, overlapping, and ungrounded paraphrase must be rejected.
    bad_cues = {
        span.evidence_id: [
            {"start_time_ms": 250, "end_time_ms": 800, "text": "Observe without division"},
            {"start_time_ms": 700, "end_time_ms": 1200, "text": "and inner noise settles."},
            {"start_time_ms": True, "end_time_ms": 1400, "text": "and inner noise settles."},
            {"start_time_ms": 1200, "end_time_ms": 2500, "text": "and inner noise settles."},
            {"start_time_ms": 1300, "end_time_ms": 1800, "text": "Invented paraphrase"},
        ]
    }
    with pytest.raises(CaptionTimingIntakeError) as exc_info:
        attach_grounded_caption_cues([span], bad_cues, strict=True)
    assert "overlapping_or_out_of_order_cue" in exc_info.value.reasons

    # Non-strict mode quarantines invalid cues explicitly and surfaces uncovered intervals.
    updated, report = attach_grounded_caption_cues([span], bad_cues, strict=False)
    assert updated[0].provenance["caption_cues"] == [
        {"start_time_ms": 250, "end_time_ms": 800, "text": "Observe without division"}
    ]
    assert report["spans"][0]["coverage"] == "partial"
    assert report["spans"][0]["uncovered_ranges"] == [{"start_time_ms": 800, "end_time_ms": 2200}]
    assert len(report["rejected_cues"]) == 4


def test_attach_grounded_cues_rejects_out_of_order_passage_text() -> None:
    span = _span()
    reversed_text_cues = {
        span.evidence_id: [
            {"start_time_ms": 250, "end_time_ms": 750, "text": "and inner noise settles."},
            {"start_time_ms": 750, "end_time_ms": 1250, "text": "Observe without division"},
        ]
    }
    with pytest.raises(CaptionTimingIntakeError) as exc_info:
        attach_grounded_caption_cues([span], reversed_text_cues, strict=True)
    assert "cue_text_order_mismatch" in exc_info.value.reasons


def test_register_timed_caption_source_forwards_cues_to_governance_store() -> None:
    client = Mock()
    expected_release = str(uuid4())
    client.rpc.return_value.execute.return_value = SimpleNamespace(data=expected_release)
    store = EvidenceGovernanceStore(client)
    span = _span()
    vtt = (
        "WEBVTT\n\n"
        "00:00:00.250 --> 00:00:00.750\n"
        "Observe without division\n\n"
        "00:00:00.750 --> 00:00:01.250\n"
        "and inner noise settles.\n"
    )
    release_id, report = register_timed_caption_source(
        store,
        corpus_id="editorial-test",
        source_identity="src-cap-1",
        tenant_id="editorial-integration",
        source_checksum="chk-1",
        spans=[span],
        vtt_by_evidence_id={span.evidence_id: vtt},
    )
    assert release_id == expected_release
    assert report["spans"][0]["accepted_cue_count"] == 2
    assert report["spans"][0]["coverage"] == "partial"

    rpc_name, rpc_args = client.rpc.call_args.args
    assert rpc_name == "register_evidence_source"
    sent_span = rpc_args["p_spans"][0]
    assert sent_span["caption_cues"] == [
        {"start_time_ms": 250, "end_time_ms": 750, "text": "Observe without division"},
        {"start_time_ms": 750, "end_time_ms": 1250, "text": "and inner noise settles."},
    ]


def test_build_caption_bundle_ignores_boolean_timestamps() -> None:
    job = {"id": str(uuid4()), "script_id": "scr-1", "job_kind": "single"}
    resolved = {
        "evidence_id": "ev-1",
        "source_id": "src-1",
        "teacher_id": "preethaji",
        "language": "en",
        "text": "Be still and know.",
        "start_time": 0.0,
        "end_time": 2.0,
        "source_start_time_ms": 0,
        "source_end_time_ms": 2000,
        "caption_cues": [{"start_time_ms": False, "end_time_ms": True, "text": "Be still"}],
    }
    bundle = build_caption_bundle(job, resolved)
    assert bundle["segments"][0]["caption_coverage"] == "passage"
    assert bundle["cues"][0]["precision"] == "passage"


@pytest.mark.asyncio
async def test_partial_playlist_and_missing_tenant_raw_text_never_report_success(
    monkeypatch,
) -> None:
    from unittest.mock import AsyncMock

    from app import telemetry_db
    from app.config import settings
    from ingest import pipeline as pipeline_mod
    from ingest.pipeline import IngestionPipeline, SafeIngestionAbort

    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    rejection_client = Mock()
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: rejection_client)
    pipeline = object.__new__(IngestionPipeline)
    pipeline._corpus_id = "test-corpus"

    monkeypatch.setattr(pipeline_mod, "is_playlist_url", lambda _url: True)
    monkeypatch.setattr(
        pipeline_mod,
        "get_playlist_video_urls",
        lambda _url: [
            {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            {"url": "https://example.invalid/not-a-youtube-video"},
        ],
    )
    monkeypatch.setattr(
        pipeline,
        "_ingest_timed_youtube",
        AsyncMock(return_value={"status": "success", "release_id": "rel-1", "spans_registered": 1}),
    )

    partial = await pipeline._ingest_url_impl(
        "https://www.youtube.com/playlist?list=PL123",
        tenant_id="tenant-a",
    )
    assert partial["status"] == "partial"
    assert partial["processed"] == 1
    assert partial["failed"] == 1
    rejected_row = rejection_client.table.return_value.insert.call_args.args[0]
    assert rejected_row["source_url"] == "https://example.invalid/not-a-youtube-video"
    assert rejected_row["reason"] == "invalid_source_video_identifier"

    with pytest.raises(SafeIngestionAbort, match="explicit tenant"):
        await pipeline.ingest_raw_text(
            "Approved teaching passage.",
            "https://example.invalid/doc",
            "Doc",
            content_type="document",
            tenant_id=None,
        )
