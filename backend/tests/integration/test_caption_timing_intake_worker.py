"""Disposable PostgREST + Celery worker integration tests for caption timing intake."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient

from app import telemetry_db
from app.api import editorial
from app.config import settings
from domain.evidence_contract import CanonicalEvidenceRecord, SourceType
from ingest.caption_timing_intake import (
    CaptionTimingIntakeError,
    register_timed_caption_source,
)
from services.evidence_governance import EvidenceGovernanceStore


def _make_clip(path: Path, *, color: str, freq_hz: int, duration_s: int = 3) -> str:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color={color}:s=160x90:r=30",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:sample_rate=48000",
            "-t",
            str(duration_s),
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.skipif(
    os.environ.get("EDITORIAL_DISPOSABLE_POSTGREST") != "1"
    or os.environ.get("EDITORIAL_TEST_MEDIA_WORKER") != "1",
    reason="Requires the disposable editorial media worker stack",
)
def test_caption_timing_intake_survives_storage_clipped_boundaries_correction_and_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tasks.editorial_media_tasks import drain_editorial_render

    client = SyncPostgrestClient("http://editorial-integration-rest:3000")
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "default_corpus_id", "editorial-test-captions")
    monkeypatch.setattr(editorial, "_EDITORIAL_SINGLETON", None)
    monkeypatch.setattr(editorial, "_dispatch_editorial_render_drain", lambda: None)

    tenant = "editorial-caption-intake"
    author, reviewer = str(uuid4()), str(uuid4())
    store = EvidenceGovernanceStore(client)

    ev_a, src_a = str(uuid4()), str(uuid4())
    ev_b, src_b = str(uuid4()), str(uuid4())
    ev_a_v2 = str(uuid4())

    quote_a_v1 = "Observe without division and inner noise settles."
    quote_a_v2 = "Observe without division and silent awareness deepens."
    quote_b = "Rest as the witness and stillness deepens."

    span_a_v1 = CanonicalEvidenceRecord(
        evidence_id=ev_a,
        source_id=src_a,
        source_type=SourceType.VIDEO,
        source_title="Caption Intake Clip A",
        canonical_uri=f"https://example.invalid/{src_a}",
        original_text=quote_a_v1,
        start_time_ms=200,
        end_time_ms=2200,
        source_version="1",
        content_hash=hashlib.sha256(quote_a_v1.encode()).hexdigest(),
    )
    span_b = CanonicalEvidenceRecord(
        evidence_id=ev_b,
        source_id=src_b,
        source_type=SourceType.VIDEO,
        source_title="Caption Intake Clip B",
        canonical_uri=f"https://example.invalid/{src_b}",
        original_text=quote_b,
        start_time_ms=300,
        end_time_ms=2500,
        source_version="1",
        content_hash=hashlib.sha256(quote_b.encode()).hexdigest(),
    )

    # Malformed / ungrounded cues are rejected explicitly before any DB write.
    with pytest.raises(CaptionTimingIntakeError):
        register_timed_caption_source(
            store,
            corpus_id=settings.default_corpus_id,
            source_identity=src_a,
            tenant_id=tenant,
            source_checksum=f"rel-{src_a}-bad",
            spans=[span_a_v1],
            vtt_by_evidence_id={
                ev_a: "WEBVTT\n\n00:00:00.250 --> 00:00:00.900\nFabricated words\n"
            },
        )

    # Intake path 1: WebVTT cues with explicit timing + partial tail gap on span A.
    # Cue 1 [250..750], Cue 2 [750..1250], Cue 3 [1400..2100] (straddles clip end if clipped at 1250ms).
    vtt_a = (
        "WEBVTT\n\n"
        "00:00:00.250 --> 00:00:00.750\n"
        "<v preethaji>Observe without division</v>\n\n"
        "00:00:00.750 --> 00:00:01.250\n"
        "and inner noise\n\n"
        "00:00:01.600 --> 00:00:02.100\n"
        "settles.\n"
    )
    rel_a, intake_a = register_timed_caption_source(
        store,
        corpus_id=settings.default_corpus_id,
        source_identity=src_a,
        tenant_id=tenant,
        source_checksum=f"rel-{src_a}-v1",
        spans=[span_a_v1],
        vtt_by_evidence_id={ev_a: vtt_a},
    )
    assert intake_a["spans"][0]["accepted_cue_count"] == 3
    assert intake_a["spans"][0]["coverage"] == "partial"

    # Intake path 2: SRT cues covering [500..1250] of span B, leaving [1250..2000] uncovered.
    srt_b = (
        "1\n"
        "00:00:00,500 --> 00:00:01,250\n"
        "Rest as the witness\n"
    )
    rel_b, intake_b = register_timed_caption_source(
        store,
        corpus_id=settings.default_corpus_id,
        source_identity=src_b,
        tenant_id=tenant,
        source_checksum=f"rel-{src_b}-v1",
        spans=[span_b],
        srt_by_evidence_id={ev_b: srt_b},
    )
    assert intake_b["spans"][0]["accepted_cue_count"] == 1

    # Verify explicit timing and exact text survived into canonical_evidence.provenance.
    stored_a = store.get_original(ev_a)
    assert stored_a is not None
    assert stored_a["provenance"]["caption_cues"] == [
        {"start_time_ms": 250, "end_time_ms": 750, "text": "Observe without division"},
        {"start_time_ms": 750, "end_time_ms": 1250, "text": "and inner noise"},
        {"start_time_ms": 1600, "end_time_ms": 2100, "text": "settles."},
    ]

    def _activate(rel_id: str, ev_id: str, teacher: str, tag: str) -> None:
        client.table("evidence_speaker_reviews").insert(
            {
                "evidence_id": ev_id,
                "teacher_id": teacher,
                "reviewer_id": reviewer,
                "evidence_ref": f"speaker-{tag}",
            }
        ).execute()
        client.rpc(
            "approve_source_release", {"p_release_id": rel_id, "p_approved_by": reviewer}
        ).execute()
        client.table("source_releases").update(
            {"rights_status": "licensed", "rights_basis_ref": f"rights-{tag}"}
        ).eq("id", rel_id).execute()
        client.rpc("activate_source_release", {"p_release_id": rel_id}).execute()

    _activate(rel_a, ev_a, "preethaji", "a1")
    _activate(rel_b, ev_b, "krishnaji", "b1")

    directory = Path(os.environ["EDITORIAL_MEDIA_ROOT"])
    sources = directory / "sources"
    sources.mkdir(exist_ok=True)
    tmp_a = sources / f"cap-a-{uuid4()}.mp4"
    tmp_b = sources / f"cap-b-{uuid4()}.mp4"
    sha_a = _make_clip(tmp_a, color="blue", freq_hz=440, duration_s=3)
    sha_b = _make_clip(tmp_b, color="red", freq_hz=880, duration_s=3)
    clip_a = tmp_a.replace(sources / f"{sha_a}.mp4")
    clip_b = tmp_b.replace(sources / f"{sha_b}.mp4")

    client.table("editorial_media_assets").insert(
        [
            {
                "release_id": rel_a,
                "asset_sha256": sha_a,
                "byte_size": clip_a.stat().st_size,
                "render_grant_ref": "grant-render-a",
                "preview_grant_ref": "grant-preview-a",
            },
            {
                "release_id": rel_b,
                "asset_sha256": sha_b,
                "byte_size": clip_b.stat().st_size,
                "render_grant_ref": "grant-render-b",
                "preview_grant_ref": "grant-preview-b",
            },
        ]
    ).execute()

    def workbench(actor: str) -> TestClient:
        app = FastAPI()
        app.include_router(editorial.router)
        app.dependency_overrides[editorial._require_admin] = lambda: {
            "sub": actor,
            "tenant_id": tenant,
        }
        app.dependency_overrides[editorial.get_container_async] = lambda: SimpleNamespace(
            telemetry_sink=SimpleNamespace(client=client)
        )
        return TestClient(app)

    with workbench(author) as http:
        created = http.post(
            "/api/editorial/projects", json={"title": "Timed Captions", "topic": "Stillness"}
        )
        assert created.status_code == 201
        project_id = created.json()["project_id"]
        path = f"/api/editorial/projects/{project_id}"
        attached = http.post(
            f"{path}/script",
            json={
                "title": "Timed Captions",
                "topic": "Stillness",
                "blocks": [
                    {
                        "block_id": "b1",
                        "block_type": "exact_quote",
                        "text": quote_a_v1,
                        "teacher_attributed": "preethaji",
                        "evidence_ids": [ev_a],
                    },
                    {
                        "block_id": "b2",
                        "block_type": "exact_quote",
                        "text": quote_b,
                        "teacher_attributed": "krishnaji",
                        "evidence_ids": [ev_b],
                    },
                ],
            },
        )
        assert attached.status_code == 200
        script_v1 = attached.json()["script"]

    with workbench(reviewer) as http:
        assert (
            http.post(
                f"{path}/approve",
                json={"script_id": script_v1["script_id"], "notes": "Approve v1"},
            ).status_code
            == 200
        )
        renders_url = f"{path}/renders"
        job = http.post(
            renders_url,
            json={
                "script_id": script_v1["script_id"],
                "segments": [
                    {"evidence_id": ev_a, "start_time_ms": 250, "end_time_ms": 1250},
                    {"evidence_id": ev_b, "start_time_ms": 500, "end_time_ms": 2000},
                ],
            },
        ).json()
        assert drain_editorial_render.delay().get(timeout=60) == "completed"

        # Segment 0 [250..1250] receives only cues within [250..1250] -> cue 3 [1400..2100] excluded.
        # Segment 1 [500..2000] starts at output_start_ms=1000, so cue [500..1250] maps to [1000..1750],
        # and uncovered [1250..2000] is surfaced as output gap [1750..2500].
        manifest = http.get(f"{renders_url}/{job['id']}/captions?format=json").json()
        assert manifest["caption_status"] == "partial"
        assert [
            (c["segment_position"], c["output_start_ms"], c["output_end_ms"], c["text"])
            for c in manifest["cues"]
        ] == [
            (0, 0, 500, "Observe without division"),
            (0, 500, 1000, "and inner noise"),
            (1, 1000, 1750, "Rest as the witness"),
        ]
        assert manifest["segments"][0]["caption_coverage"] == "cue_backed"
        assert manifest["segments"][1]["caption_coverage"] == "partial"
        assert manifest["segments"][1]["missing_ranges"] == [
            {
                "source_start_time_ms": 1250,
                "source_end_time_ms": 2000,
                "output_start_ms": 1750,
                "output_end_ms": 2500,
            }
        ]
        vtt_text = http.get(f"{renders_url}/{job['id']}/captions").text
        assert "settles." not in vtt_text
        assert "00:00:01.000 --> 00:00:01.750" in vtt_text

        # Source correction: register v2 of source A with corrected text and updated cue timing.
        span_a_v2 = CanonicalEvidenceRecord(
            evidence_id=ev_a_v2,
            source_id=src_a,
            source_type=SourceType.VIDEO,
            source_title="Caption Intake Clip A (Corrected)",
            canonical_uri=f"https://example.invalid/{src_a}",
            original_text=quote_a_v2,
            start_time_ms=200,
            end_time_ms=2200,
            source_version="2",
            content_hash=hashlib.sha256(quote_a_v2.encode()).hexdigest(),
        )
        rel_a_v2, _ = register_timed_caption_source(
            store,
            corpus_id=settings.default_corpus_id,
            source_identity=src_a,
            tenant_id=tenant,
            source_checksum=f"rel-{src_a}-v2",
            spans=[span_a_v2],
            cues_by_evidence_id={
                ev_a_v2: [
                    {"start_time_ms": 250, "end_time_ms": 1250, "text": "Observe without division"},
                    {
                        "start_time_ms": 1250,
                        "end_time_ms": 2200,
                        "text": "and silent awareness deepens.",
                    },
                ]
            },
        )
        _activate(rel_a_v2, ev_a_v2, "preethaji", "a2")
        client.table("editorial_media_assets").insert(
            {
                "release_id": rel_a_v2,
                "asset_sha256": sha_a,
                "byte_size": clip_a.stat().st_size,
                "render_grant_ref": "grant-render-a2",
                "preview_grant_ref": "grant-preview-a2",
            }
        ).execute()

        # Superseding rel_a with rel_a_v2 immediately blocks stale v1 artifact & captions.
        assert http.get(f"{renders_url}/{job['id']}/artifact").status_code == 422
        assert http.get(f"{renders_url}/{job['id']}/captions").status_code == 422

    # Author attaches new script revision referencing corrected ev_a_v2.
    with workbench(author) as http:
        revised = http.post(
            f"{path}/script",
            json={
                "title": "Timed Captions",
                "topic": "Stillness",
                "expected_script_id": script_v1["script_id"],
                "blocks": [
                    {
                        "block_id": "b1",
                        "block_type": "exact_quote",
                        "text": quote_a_v2,
                        "teacher_attributed": "preethaji",
                        "evidence_ids": [ev_a_v2],
                    },
                    {
                        "block_id": "b2",
                        "block_type": "exact_quote",
                        "text": quote_b,
                        "teacher_attributed": "krishnaji",
                        "evidence_ids": [ev_b],
                    },
                ],
            },
        )
        assert revised.status_code == 200
        script_v2 = revised.json()["script"]

    with workbench(reviewer) as http:
        # Stale script_v1 approval must be denied.
        assert (
            http.post(
                f"{path}/approve",
                json={"script_id": script_v1["script_id"], "notes": "Stale"},
            ).status_code
            == 422
        )
        assert (
            http.post(
                f"{path}/approve",
                json={"script_id": script_v2["script_id"], "notes": "Approve v2"},
            ).status_code
            == 200
        )
        job_v2 = http.post(
            renders_url,
            json={
                "script_id": script_v2["script_id"],
                "segments": [
                    {"evidence_id": ev_a_v2, "start_time_ms": 250, "end_time_ms": 2200},
                    {"evidence_id": ev_b, "start_time_ms": 500, "end_time_ms": 1250},
                ],
            },
        ).json()
        assert drain_editorial_render.delay().get(timeout=60) == "completed"
        manifest_v2 = http.get(f"{renders_url}/{job_v2['id']}/captions?format=json").json()
        assert manifest_v2["caption_status"] == "complete"
        assert [c["text"] for c in manifest_v2["cues"]] == [
            "Observe without division",
            "and silent awareness deepens.",
            "Rest as the witness",
        ]

        # Withdrawal of corrected release denies MP4, VTT, SRT, JSON immediately.
        store.withdraw(rel_a_v2, "withdrawn corrected source")
        assert http.get(f"{renders_url}/{job_v2['id']}/artifact").status_code == 422
        assert http.get(f"{renders_url}/{job_v2['id']}/captions").status_code == 422
        assert http.get(f"{renders_url}/{job_v2['id']}/captions?format=srt").status_code == 422
        assert http.get(f"{renders_url}/{job_v2['id']}/captions?format=json").status_code == 422
