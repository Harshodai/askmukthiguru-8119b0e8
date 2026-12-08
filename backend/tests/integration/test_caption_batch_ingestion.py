"""Exercise the ordinary batch ingest entry point against disposable PostgreSQL."""

from __future__ import annotations

import os
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from postgrest import SyncPostgrestClient
from postgrest.exceptions import APIError
from qdrant_client import QdrantClient, models

from app import dependencies, telemetry_db
from app.api import ingest as ingest_api
from app.config import settings
from ingest import pipeline as pipeline_module
from ingest import youtube_loader
from ingest.pipeline import IngestionPipeline, SafeIngestionAbort
from services import embedding_service
from services.evidence_governance import EvidenceGovernanceStore
from tasks.evidence_outbox_tasks import drain_evidence_outbox
from tasks.ingest_tasks import ingest_playlist, orchestrate_ingestion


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
            {"url": f"https://youtu.be/{original_video}", "title": "Synthetic caption source"},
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
            assert result["status"] == "partial"
            assert result["processed"] == 1 and result["chunks_indexed"] == 0
            assert [row["status"] for row in result["results"]] == ["success", "rejected"]
            return result["results"][0]["release_id"]

        release = await ingest()
        assert await ingest() == release
        single = await pipeline.ingest_url(source_url, tenant_id=tenant)
        assert single["release_id"] == release
        [release_row] = (
            db.table("source_releases")
            .select("status,rights_status,source_identity,source_url")
            .eq("id", release)
            .execute()
            .data
        )
        assert release_row == {
            "status": "pending",
            "rights_status": "unverified",
            "source_identity": original_video,
            "source_url": source_url,
        }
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
        assert not (
            db.table("evidence_speaker_reviews")
            .select("evidence_id")
            .eq("evidence_id", span["evidence_id"])
            .execute()
            .data
        )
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
            .select("reason,gate_layer,chunk_index,source_start_time_ms,source_end_time_ms")
            .eq("source_url", source_url)
            .eq("reason", "timed_caption_intake:malformed_cue_fields")
            .execute()
            .data
        )
        assert malformed_row == {
            "reason": "timed_caption_intake:malformed_cue_fields",
            "gate_layer": "quality_gate_tier_1",
            "chunk_index": 1,
            "source_start_time_ms": None,
            "source_end_time_ms": 2315,
        }

        cues[1] = {**cues[1], "start_time_ms": 900, "end_time_ms": 2315}
        overlapping = await pipeline.ingest_url(source_url, tenant_id=tenant)
        assert overlapping["status"] == "rejected"
        [overlap_row] = (
            db.table("corpus_gate_rejections")
            .select("reason,chunk_index,source_start_time_ms,source_end_time_ms")
            .eq("source_url", source_url)
            .eq("reason", "timed_caption_intake:overlapping_or_out_of_order_cue")
            .execute()
            .data
        )
        assert overlap_row == {
            "reason": "timed_caption_intake:overlapping_or_out_of_order_cue",
            "chunk_index": 1,
            "source_start_time_ms": 900,
            "source_end_time_ms": 2315,
        }

        def transport_timeout(*args, **kwargs):
            raise TimeoutError("Synthetic caption transport timeout")

        monkeypatch.setattr(youtube_loader, "fetch_timed_youtube_captions", transport_timeout)
        with pytest.raises(TimeoutError, match="Synthetic caption transport timeout"):
            await pipeline.ingest_url(source_url, tenant_id=tenant)
        source_rejections = (
            db.table("corpus_gate_rejections")
            .select("reason")
            .eq("source_url", source_url)
            .execute()
            .data
        )
        assert sorted(row["reason"] for row in source_rejections) == [
            "missing_explicit_tenant",
            "timed_caption_intake:malformed_cue_fields",
            "timed_caption_intake:overlapping_or_out_of_order_cue",
        ]


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.environ.get("EDITORIAL_DISPOSABLE_POSTGREST") != "1",
    reason="Requires disposable PostgreSQL/PostgREST and Qdrant fixtures",
)
async def test_playlist_worker_retries_registers_correction_and_projects_withdrawal(
    monkeypatch,
):
    """Prove the queued playlist -> video worker -> canonical outbox/Qdrant path."""
    import celery
    from fastapi import BackgroundTasks, Request

    tenant, corpus = f"caption-worker-{uuid4().hex}", f"caption-worker-{uuid4().hex}"
    reviewer = str(uuid4())
    video_id = uuid4().hex[:11]
    untimed_id = uuid4().hex[:11]
    playlist_url = "https://www.youtube.com/playlist?list=PL12345678901234567890"
    source_url = f"https://www.youtube.com/watch?v={video_id}"
    collection = f"governed_evidence_batch_{uuid4().hex[:16]}"
    cues = [
        {"start_time_ms": 240, "end_time_ms": 950, "text": "Observe without division."},
        {"start_time_ms": 1300, "end_time_ms": 2200, "text": "Attention settles naturally."},
    ]
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.setattr(settings, "canonical_evidence_collection", collection)
    monkeypatch.setattr(settings, "canonical_evidence_memgraph_projection_enabled", False)
    monkeypatch.setattr(settings, "canonical_evidence_okf_projection_enabled", False)
    monkeypatch.setattr(settings, "default_corpus_id", corpus)
    monkeypatch.setattr(settings, "supabase_url", "")
    monkeypatch.setattr(settings, "supabase_service_key", "")
    monkeypatch.setattr(settings, "supabase_key", "")
    # The API and workers share this guard. All playlist/caption fetches below
    # are synthetic and the Compose network is internal.
    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", lambda: None)

    def playlist_videos(_):
        return [
            {"url": source_url, "title": "Synthetic worker caption"},
            {"url": f"https://www.youtube.com/watch?v={untimed_id}", "title": "No captions"},
        ]

    monkeypatch.setattr(pipeline_module, "get_playlist_video_urls", playlist_videos)
    monkeypatch.setattr(youtube_loader, "get_playlist_video_urls", playlist_videos)
    fetch_calls = {video_id: 0, untimed_id: 0}

    def fetch_timed(video, **_kwargs):
        fetch_calls[video] += 1
        if video == video_id and fetch_calls[video] == 1:
            raise TimeoutError("synthetic transient caption transport failure")
        return ("en", cues.copy()) if video == video_id else ("", [])

    monkeypatch.setattr(youtube_loader, "fetch_timed_youtube_captions", fetch_timed)
    monkeypatch.setattr(ingest_api, "is_valid_youtube_url", lambda _url: True)
    monkeypatch.setattr(pipeline_module, "is_url_safe", lambda _url: True)
    monkeypatch.setattr("services.web_search_guardrails.check_url_safety", lambda _url: (True, ""))
    monkeypatch.setattr("services.tenant_context.get_tenant_id_from_user", lambda _user: tenant)
    queued = {}
    single_queued = {}
    monkeypatch.setattr(
        ingest_playlist,
        "apply_async",
        lambda *, args, kwargs=None, **_options: queued.update(args=args, kwargs=kwargs or {}),
    )
    monkeypatch.setattr(
        orchestrate_ingestion,
        "apply_async",
        lambda *, args, kwargs=None, **_options: single_queued.update(
            args=args, kwargs=kwargs or {}
        ),
    )

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
    ):
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        pipeline = object.__new__(IngestionPipeline)
        pipeline._corpus_id = corpus
        cache = SimpleNamespace(invalidate_all=lambda: None)
        container = SimpleNamespace(
            ingestion=pipeline,
            qdrant_client=qdrant,
            exact_cache=cache,
            semantic_cache=cache,
        )
        monkeypatch.setattr(dependencies, "get_container", lambda: container)
        monkeypatch.setattr(
            embedding_service,
            "get_embedding_service",
            lambda: SimpleNamespace(encode_single=lambda _text: [1.0, 0.0, 0.0]),
        )
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(size=3, distance=models.Distance.COSINE)
            },
        )
        # The disposable PostgreSQL fixture may have prior test events. Drain them
        # before injecting the one deliberate projection failure below.
        for _ in range(32):
            if not drain_evidence_outbox.run().get("qdrant", 0):
                break
        else:
            pytest.fail("pre-existing disposable Qdrant deliveries did not drain")

        request = Request({"type": "http", "method": "POST", "path": "/api/ingest", "headers": []})
        response = await ingest_api.ingest_endpoint(
            request,
            ingest_api.IngestRequest(url=playlist_url, tags=["attention"]),
            BackgroundTasks(),
            user={"is_superuser": True, "tenant_id": tenant},
            container=SimpleNamespace(supabase_client=None),
            _tenant=tenant,
        )
        assert response.status == "processing"
        assert queued["kwargs"] == {"tenant_id": tenant, "require_governed": True}
        assert queued["args"] == [playlist_url, "en", ["attention"], None, False]

        single_response = await ingest_api.ingest_endpoint(
            request,
            ingest_api.IngestRequest(url=source_url, tags=["attention"], max_accuracy=False),
            BackgroundTasks(),
            user={"is_superuser": True, "tenant_id": tenant},
            container=SimpleNamespace(supabase_client=None),
            _tenant=tenant,
        )
        assert single_response.status == "processing"
        assert single_queued["kwargs"] == {
            "max_accuracy": False,
            "tenant_id": tenant,
            "require_governed": True,
        }

        children = []

        def capture_chord(header):
            children.extend(header)
            return lambda _callback: None

        monkeypatch.setattr(celery, "chord", capture_chord)
        monkeypatch.setattr("celery.app.task.Task.update_state", lambda *_args, **_kwargs: None)
        # Celery's worker body is run synchronously with the captured queued arguments.
        playlist_result = ingest_playlist.apply(
            args=queued["args"], kwargs=queued["kwargs"], throw=False
        ).get()
        assert playlist_result["video_count"] == 2
        assert len(children) == 2
        assert all(child.kwargs["tenant_id"] == tenant for child in children)
        assert all(child.kwargs["require_governed"] is True for child in children)

        def run_worker_with_retries(task, args, kwargs):
            result = task.apply(args=args, kwargs=kwargs, throw=False)
            for retry_count in range(1, 4):
                if result.state != "RETRY":
                    return result.get(propagate=True)
                result = task.apply(args=args, kwargs=kwargs, retries=retry_count, throw=False)
            return result.get(propagate=True)

        video_results = [
            run_worker_with_retries(orchestrate_ingestion, child.args, child.kwargs)
            for child in children
        ]
        assert video_results[0]["result"]["publication_state"] == "pending_review"
        assert video_results[1].get("result", video_results[1])["status"] == "rejected"
        assert fetch_calls[video_id] >= 2  # Celery retried the transient caption failure.

        def release_for(version: int) -> tuple[str, str]:
            rows = (
                db.table("source_releases")
                .select("id")
                .eq("source_identity", video_id)
                .eq("release_version", version)
                .execute()
                .data
            )
            assert len(rows) == 1
            release_id = rows[0]["id"]
            evidence = (
                db.table("canonical_evidence")
                .select("evidence_id,original_text,start_time_ms,end_time_ms,provenance")
                .eq("release_id", release_id)
                .execute()
                .data
            )
            assert len(evidence) == 1
            assert evidence[0]["provenance"]["caption_cues"] == cues
            return release_id, evidence[0]["evidence_id"]

        def approve(release_id: str, evidence_id: str, suffix: str) -> None:
            db.table("evidence_speaker_reviews").insert(
                {
                    "evidence_id": evidence_id,
                    "teacher_id": "preethaji",
                    "reviewer_id": reviewer,
                    "evidence_ref": f"synthetic caption review {suffix}",
                }
            ).execute()
            db.rpc(
                "approve_source_release", {"p_release_id": release_id, "p_approved_by": reviewer}
            ).execute()
            db.table("source_releases").update(
                {"rights_status": "licensed", "rights_basis_ref": f"fixture-rights-{suffix}"}
            ).eq("id", release_id).execute()
            db.rpc("activate_source_release", {"p_release_id": release_id}).execute()

        def drain_until_idle(*, fail_first=False):
            failed_once = False
            for _ in range(8):
                if fail_first and not failed_once:
                    monkeypatch.setattr(
                        embedding_service,
                        "get_embedding_service",
                        lambda: SimpleNamespace(
                            encode_single=lambda _text: (_ for _ in ()).throw(
                                ConnectionError("synthetic projection interruption")
                            )
                        ),
                    )
                    with pytest.raises(RuntimeError, match="projection failed for qdrant"):
                        drain_evidence_outbox.run()
                    failed_once = True
                    monkeypatch.setattr(
                        embedding_service,
                        "get_embedding_service",
                        lambda: SimpleNamespace(encode_single=lambda _text: [1.0, 0.0, 0.0]),
                    )
                    continue
                counts = drain_evidence_outbox.run()
                if not any(counts.values()):
                    return
            pytest.fail("Qdrant evidence outbox did not become idle")

        def tenant_points():
            points, _ = qdrant.scroll(
                collection_name=collection,
                scroll_filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="tenant_id", match=models.MatchValue(value=tenant)
                        )
                    ]
                ),
                with_payload=True,
                with_vectors=False,
            )
            return points

        release_v1, evidence_v1 = release_for(1)
        approve(release_v1, evidence_v1, "v1")
        drain_until_idle(fail_first=True)
        points_after_v1 = tenant_points()
        assert len(points_after_v1) == 1, [
            (point.payload.get("tenant_id"), point.payload.get("release_id"))
            for point in points_after_v1
        ]
        [point_v1] = points_after_v1
        assert point_v1.payload["release_id"] == release_v1
        assert point_v1.payload["domain_rights_status"] == "licensed"
        assert point_v1.payload["speaker_verified"] is True

        cues[:] = [
            {"start_time_ms": 240, "end_time_ms": 950, "text": "Observe without division."},
            {"start_time_ms": 1300, "end_time_ms": 2400, "text": "Attention becomes quiet."},
        ]
        # Re-run the actual playlist worker to exercise correction through the same batch caller.
        second_children = []
        monkeypatch.setattr(
            celery, "chord", lambda header: second_children.extend(header) or (lambda _cb: None)
        )
        ingest_playlist.apply(args=queued["args"], kwargs=queued["kwargs"], throw=False).get()
        correction_results = [
            run_worker_with_retries(orchestrate_ingestion, child.args, child.kwargs)
            for child in second_children
        ]
        assert correction_results[0]["result"]["publication_state"] == "pending_review"
        release_v2, evidence_v2 = release_for(2)
        assert release_v2 != release_v1 and evidence_v2 != evidence_v1
        approve(release_v2, evidence_v2, "v2")
        drain_until_idle()
        points = {point.payload["release_id"]: point for point in tenant_points()}
        assert points[release_v1].payload["domain_rights_status"] == "unverified"
        assert points[release_v2].payload["domain_rights_status"] == "licensed"
        assert points[release_v2].payload["verbatim_text"].endswith("Attention becomes quiet.")

        EvidenceGovernanceStore(db).withdraw(release_v2, "fixture withdrawal after correction")
        drain_until_idle()
        points = {point.payload["release_id"]: point for point in tenant_points()}
        assert points[release_v1].payload["domain_rights_status"] == "unverified"
        assert points[release_v2].payload["domain_rights_status"] == "unverified"
