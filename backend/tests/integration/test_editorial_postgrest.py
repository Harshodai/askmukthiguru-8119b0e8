"""Editorial HTTP lifecycle using a disposable PostgREST database.

Apply the source release, editorial intelligence, editorial persistence, evidence
governance, and atomic editorial commit migrations. Connect the backend test
container to that stack's private network with EDITORIAL_DISPOSABLE_POSTGREST=1.
Run `bash backend/tests/integration/run_editorial_media.sh` from the repository
root to include the real Redis, restarted Celery worker, and synthetic FFmpeg clip.
The launcher mounts the checkout read-only and tears down its own disposable stack.
"""

from __future__ import annotations

import hashlib
import json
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


@pytest.mark.skipif(
    os.environ.get("EDITORIAL_DISPOSABLE_POSTGREST") != "1",
    reason="Requires the disposable editorial integration network",
)
def test_editorial_http_lifecycle_with_durable_governed_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = SyncPostgrestClient("http://editorial-integration-rest:3000")
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "default_corpus_id", "editorial-test")
    monkeypatch.setattr(editorial, "_EDITORIAL_SINGLETON", None)
    monkeypatch.setattr(editorial, "_dispatch_editorial_render_drain", lambda: None)

    evidence_id, source_id = str(uuid4()), str(uuid4())
    author, reviewer = str(uuid4()), str(uuid4())
    tenant = "editorial-integration"
    # Why (fixture, not code): the M4 trigger validate_evidence_speaker_review
    # rejects a teacher registered only under another tenant ('oneness') for
    # this synthetic tenant.  The tenant must own its teacher row, exactly as
    # a real second guru would; the production check stays untouched.
    client.table("teacher_registry").upsert(
        {
            "tenant_id": tenant,
            "teacher_id": "preethaji",
            "display_name": "Sri Preethaji",
            "confirming_review_choice": "sri_preethaji",
            "aliases": ["preethaji"],
        },
        on_conflict="tenant_id,teacher_id",
    ).execute()
    quote = "Be still and know."
    source_url = f"https://example.invalid/{source_id}"
    release = (
        client.rpc(
            "register_evidence_source",
            {
                "p_corpus_id": settings.default_corpus_id,
                "p_tenant_id": tenant,
                "p_source_url": source_url,
                "p_source_identity": source_id,
                "p_checksum": "disposable-release",
                "p_spans": [
                    {
                        "evidence_id": evidence_id,
                        "source_id": source_id,
                        "source_type": "video",
                        "canonical_uri": source_url,
                        "source_version": "1",
                        "original_text": quote,
                        "start_time_ms": 250,
                        "end_time_ms": 1250,
                        "content_hash": hashlib.sha256(quote.encode()).hexdigest(),
                    }
                ],
            },
        )
        .execute()
        .data
    )
    client.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": evidence_id,
            "teacher_id": "preethaji",
            "reviewer_id": reviewer,
            "evidence_ref": "disposable speaker packet",
        }
    ).execute()
    client.rpc(
        "approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}
    ).execute()
    client.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "disposable rights register"}
    ).eq("id", release).execute()
    client.rpc("activate_source_release", {"p_release_id": release}).execute()

    def workbench(actor: str, scope: str = tenant) -> TestClient:
        app = FastAPI()
        app.include_router(editorial.router)
        app.dependency_overrides[editorial._require_admin] = lambda: {
            "sub": actor,
            "tenant_id": scope,
        }
        app.dependency_overrides[editorial.get_container_async] = lambda: SimpleNamespace(
            telemetry_sink=SimpleNamespace(client=client)
        )
        return TestClient(app)

    pre_scope_project = "00000000-0000-4000-8000-000000000003"
    historical = (
        client.table("editorial_projects")
        .select("id,tenant_id")
        .eq("id", pre_scope_project)
        .single()
        .execute()
        .data
    )
    assert historical == {"id": pre_scope_project, "tenant_id": None}
    for scope in (tenant, "oneness"):
        with workbench(author, scope) as http:
            assert http.get(f"/api/editorial/projects/{pre_scope_project}").status_code == 404
            listed = http.get("/api/editorial/projects")
            assert listed.status_code == 200
            assert pre_scope_project not in {p["project_id"] for p in listed.json()["projects"]}

    with workbench(author) as http:
        created = http.post(
            "/api/editorial/projects", json={"title": "Stillness", "topic": "Stillness"}
        )
        assert created.status_code == 201, created.text
        assert created.json()["script_evidence_status"] == "no_script"
        project_id = created.json()["project_id"]
        path = f"/api/editorial/projects/{project_id}"
        service = editorial._EDITORIAL_SINGLETON
        assert service is not None
        resolver = service._evidence_resolver
        assert resolver is not None
        # The dossier fixture reuses the real scoped resolver without needing vector retrieval.
        monkeypatch.setattr(
            service, "_search_fn", lambda *args: list(resolver([evidence_id]).values())
        )
        researched = http.post(f"{path}/dossier", json={"topic": "Stillness"})
        assert researched.status_code == 200, researched.text
        assert researched.json()["dossier_evidence_status"] == "saved_snapshot"
        dossier = researched.json()["dossier"]
        assert [item["evidence_id"] for item in dossier["evidence_items"]] == [evidence_id]
        script_payload = {
            "title": "Stillness",
            "topic": "Stillness",
            "blocks": [
                {
                    "block_id": "quote",
                    "block_type": "exact_quote",
                    "text": quote,
                    "teacher_attributed": "preethaji",
                    "evidence_ids": [evidence_id],
                }
            ],
        }
        attached = http.post(f"{path}/script", json=script_payload)
        assert attached.status_code == 200, attached.text
        script = attached.json()["script"]
        assert script["verification"]["passed"]
        stale_attach = http.post(
            f"{path}/script", json={**script_payload, "expected_script_id": "stale-script-id"}
        )
        assert stale_attach.status_code == 409, stale_attach.text
        assert http.get(path).json()["script"]["script_id"] == script["script_id"]
        request = {"script_id": script["script_id"], "notes": "Reviewed source and attribution"}
        assert http.post(f"{path}/approve", json=request).status_code == 422

    monkeypatch.setattr(editorial, "_EDITORIAL_SINGLETON", None)
    with workbench(reviewer, "unrelated-tenant") as http:
        assert http.get(path).status_code == 404
        assert http.get("/api/editorial/projects").json() == {"projects": []}
        assert http.post(f"{path}/approve", json=request).status_code == 404

    with workbench(reviewer) as http:
        assert http.get(path).json()["script"]["script_id"] == script["script_id"]
        approved = http.post(f"{path}/approve", json=request)
        assert approved.status_code == 200, approved.text
        if os.environ.get("EDITORIAL_TEST_MEDIA_WORKER") == "1":
            verify_media_render(http, client, path, tenant, workbench, script, evidence_id, release)
        assert approved.json()["approved_by"] == reviewer
        assert [event["event"] for event in approved.json()["audit_log"]] == [
            "project_created",
            "dossier_attached",
            "script_attached",
            "human_approved",
        ]
        published = http.post(f"{path}/publish")
        assert published.status_code == 200, published.text
        assert published.json()["status"] == "published"
    # Simulate an application restart (clear in-process singleton) and verify published state reloads from Postgres.
    monkeypatch.setattr(editorial, "_EDITORIAL_SINGLETON", None)
    with workbench(reviewer) as restarted_http:
        for response in (restarted_http.get(path), restarted_http.get("/api/editorial/projects")):
            assert response.status_code == 200, response.text
            assert response.headers["Cache-Control"] == "no-store"
            body = response.json()
            project = (
                next(p for p in body["projects"] if p["project_id"] == project_id)
                if "projects" in body
                else body
            )
            assert project["status"] == "published"
            assert project["approved_by"] == reviewer
            assert project["approved_script_id"] == script["script_id"]
            assert project["script_evidence_status"] == "eligible"

    with workbench(author) as http:
        revised = http.post(f"{path}/script", json=script_payload)
        assert revised.status_code == 200, revised.text
        revised_project = revised.json()
        assert revised_project["status"] == "review"
        assert revised_project["approved_by"] is None
        assert revised_project["published_at"] is None

    with workbench(reviewer) as http:
        assert http.post(f"{path}/approve", json=request).status_code == 422
        request["script_id"] = revised_project["script"]["script_id"]
        approved = http.post(f"{path}/approve", json=request)
        assert approved.status_code == 200, approved.text
        with monkeypatch.context() as outage:
            outage.setattr(telemetry_db, "_get_client", lambda: None)
            unavailable = http.get(path)
            assert unavailable.status_code == 200, unavailable.text
            assert unavailable.json()["script_evidence_status"] == "unavailable"

        client.rpc(
            "withdraw_evidence_release",
            {"p_release_id": release, "p_reason": "disposable withdrawal"},
        ).execute()
        denied = http.post(f"{path}/publish")
        assert denied.status_code == 422
        detail = http.get(path).json()
        assert detail["status"] == "approved"
        assert detail["script_evidence_status"] == "ineligible"
        assert detail["dossier_evidence_status"] == "saved_snapshot"
        assert detail["dossier"] == dossier
        assert detail["script"]["verification"]["passed"]
        assert detail["approved_script_id"] == request["script_id"]
        listed = http.get("/api/editorial/projects").json()["projects"]
        assert next(p for p in listed if p["project_id"] == project_id) == detail


def verify_media_render(
    http: TestClient,
    client: SyncPostgrestClient,
    path: str,
    tenant: str,
    workbench,
    script: dict,
    evidence_id: str,
    release: str,
) -> None:
    from tasks.editorial_media_tasks import drain_editorial_render

    directory = Path(os.environ["EDITORIAL_MEDIA_ROOT"])
    sources = directory / "sources"
    sources.mkdir(exist_ok=True)
    clip = sources / f"fixture-{uuid4()}.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=160x90:r=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "aac",
            str(clip),
        ],
        check=True,
    )
    asset_digest = hashlib.sha256(clip.read_bytes()).hexdigest()
    clip = clip.replace(sources / f"{asset_digest}.mp4")
    url = f"{path}/renders"
    payload = {"script_id": script["script_id"], "evidence_id": evidence_id}
    assert http.post(url, json=payload).status_code == 422
    client.table("editorial_media_assets").insert(
        {
            "release_id": release,
            "asset_sha256": asset_digest,
            "byte_size": clip.stat().st_size,
            "render_grant_ref": "disposable render grant",
        }
    ).execute()
    enqueued = http.post(url, json=payload)
    assert enqueued.status_code == 202, enqueued.text
    render = enqueued.json()
    assert render["state"] == "queued"
    assert http.post(url, json=payload).json()["id"] == render["id"]
    assert http.post(url, json={**payload, "evidence_id": "other"}).status_code == 422
    interrupted = client.rpc("claim_editorial_render", {}).execute().data[0]
    assert interrupted["id"] == render["id"]
    # Recover a worker that vanished after taking the lease.
    client.table("editorial_media_jobs").update({"lease_until": "2000-01-01T00:00:00Z"}).eq(
        "id", render["id"]
    ).execute()
    assert drain_editorial_render.delay().get(timeout=60) == "completed"
    finished = http.get(url).json()["renders"][0]
    assert finished["state"] == "completed" and finished["attempts"] == 2
    artifact = f"{url}/{render['id']}/artifact"
    assert http.get(artifact).status_code == 422
    client.table("editorial_media_assets").update(
        {"preview_grant_ref": "disposable preview grant"}
    ).eq("release_id", release).execute()
    received = http.get(artifact)
    assert received.status_code == 200, received.text
    assert received.headers["cache-control"] == "private, no-store"
    assert received.headers["content-type"] == "video/mp4"
    assert b"ftyp" in received.content[:16]

    captions_url = f"{url}/{render['id']}/captions"
    vtt_resp = http.get(captions_url)
    assert vtt_resp.status_code == 200, vtt_resp.text
    assert vtt_resp.headers["cache-control"] == "private, no-store"
    assert vtt_resp.headers["x-content-type-options"] == "nosniff"
    assert vtt_resp.headers["x-caption-status"] == "complete"
    assert vtt_resp.headers["content-type"].startswith("text/vtt")
    assert "00:00:00.000 --> 00:00:01.000" in vtt_resp.text
    assert "Be still and know." in vtt_resp.text
    assert str(directory) not in vtt_resp.text

    cap_json = http.get(f"{captions_url}?format=json")
    assert cap_json.status_code == 200, cap_json.text
    cap_body = cap_json.json()
    assert cap_body["caption_status"] == "complete"
    assert cap_body["segments"][0]["evidence_id"] == evidence_id
    assert cap_body["segments"][0]["source_start_time_ms"] == 250
    assert cap_body["segments"][0]["source_end_time_ms"] == 1250
    assert cap_body["segments"][0]["output_start_ms"] == 0
    assert cap_body["segments"][0]["output_end_ms"] == 1000
    assert str(directory) not in cap_json.text

    with workbench(str(uuid4()), f"{tenant}-other") as outsider:
        assert outsider.get(artifact).status_code == 404
        assert outsider.get(captions_url).status_code == 404
    client.table("editorial_media_assets").update({"preview_grant_ref": None}).eq(
        "release_id", release
    ).execute()
    assert http.get(artifact).status_code == 422
    assert http.get(captions_url).status_code == 422
    # Restore preview_grant_ref so this authorized single-clip artifact remains playable for retention checks.
    client.table("editorial_media_assets").update(
        {"preview_grant_ref": "disposable preview grant"}
    ).eq("release_id", release).execute()


def _make_synthetic_clip(path: Path, *, color: str, freq_hz: int, duration_s: int = 3) -> str:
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


def _sample_frame_rgb(mp4_path: Path, timestamp_s: float) -> tuple[int, int, int]:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{timestamp_s:.3f}",
            "-i",
            str(mp4_path),
            "-vframes",
            "1",
            "-vf",
            "scale=1:1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    )
    assert len(proc.stdout) == 3
    return proc.stdout[0], proc.stdout[1], proc.stdout[2]


@pytest.mark.skipif(
    os.environ.get("EDITORIAL_DISPOSABLE_POSTGREST") != "1"
    or os.environ.get("EDITORIAL_TEST_MEDIA_WORKER") != "1",
    reason="Requires the disposable editorial media worker stack",
)
def test_editorial_multi_clip_sequence_render_recovery_and_withdrawal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tasks.editorial_media_tasks import drain_editorial_render

    client = SyncPostgrestClient("http://editorial-integration-rest:3000")
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "default_corpus_id", "editorial-test")
    monkeypatch.setattr(editorial, "_EDITORIAL_SINGLETON", None)
    monkeypatch.setattr(editorial, "_dispatch_editorial_render_drain", lambda: None)

    tenant = "editorial-integration"
    # Why (fixture, not code): the M4 trigger validate_evidence_speaker_review
    # rejects a teacher registered only under another tenant ('oneness') for
    # this synthetic tenant.  The tenant must own its teacher row, exactly as
    # a real second guru would; the production check stays untouched.
    client.table("teacher_registry").upsert(
        [
            {
                "tenant_id": tenant,
                "teacher_id": code,
                "display_name": f"Sri {code.title()}",
                "confirming_review_choice": f"sri_{code}",
                "aliases": [code],
            }
            for code in ("preethaji", "krishnaji")
        ],
        on_conflict="tenant_id,teacher_id",
    ).execute()
    author, reviewer = str(uuid4()), str(uuid4())
    ev_a, src_a = str(uuid4()), str(uuid4())
    ev_b, src_b = str(uuid4()), str(uuid4())
    ev_unlocated, src_unlocated = str(uuid4()), str(uuid4())
    quote_a = "Observe without division and inner noise settles."
    quote_b = "Rest as the witness and stillness deepens."
    quote_unlocated = "A passage without a reviewed time range."

    def _register_and_activate(
        ev_id: str,
        src_id: str,
        text: str,
        teacher: str,
        start_ms: int | None,
        end_ms: int | None,
        caption_cues: list[dict] | None = None,
    ) -> str:
        source_url = f"https://example.invalid/{src_id}"
        span_payload = {
            "evidence_id": ev_id,
            "source_id": src_id,
            "source_type": "video",
            "canonical_uri": source_url,
            "source_version": "1",
            "original_text": text,
            "start_time_ms": start_ms,
            "end_time_ms": end_ms,
            "content_hash": hashlib.sha256(text.encode()).hexdigest(),
        }
        if caption_cues is not None:
            span_payload["caption_cues"] = caption_cues
        rel_id = (
            client.rpc(
                "register_evidence_source",
                {
                    "p_corpus_id": settings.default_corpus_id,
                    "p_tenant_id": tenant,
                    "p_source_url": source_url,
                    "p_source_identity": src_id,
                    "p_checksum": f"rel-{src_id}",
                    "p_spans": [span_payload],
                },
            )
            .execute()
            .data
        )
        client.table("evidence_speaker_reviews").insert(
            {
                "evidence_id": ev_id,
                "teacher_id": teacher,
                "reviewer_id": reviewer,
                "evidence_ref": f"speaker-{src_id}",
            }
        ).execute()
        client.rpc(
            "approve_source_release", {"p_release_id": rel_id, "p_approved_by": reviewer}
        ).execute()
        client.table("source_releases").update(
            {"rights_status": "licensed", "rights_basis_ref": f"rights-{src_id}"}
        ).eq("id", rel_id).execute()
        client.rpc("activate_source_release", {"p_release_id": rel_id}).execute()
        return rel_id

    rel_a = _register_and_activate(
        ev_a,
        src_a,
        quote_a,
        "preethaji",
        200,
        2200,
        caption_cues=[
            {"start_time_ms": 250, "end_time_ms": 750, "text": "Observe without division"},
            {"start_time_ms": 750, "end_time_ms": 1250, "text": "and inner noise settles."},
        ],
    )
    rel_b = _register_and_activate(ev_b, src_b, quote_b, "krishnaji", 300, 2500)
    rel_unlocated = _register_and_activate(
        ev_unlocated, src_unlocated, quote_unlocated, "preethaji", None, None
    )

    directory = Path(os.environ["EDITORIAL_MEDIA_ROOT"])
    sources = directory / "sources"
    sources.mkdir(exist_ok=True)
    tmp_a = sources / f"fixture-a-{uuid4()}.mp4"
    tmp_b = sources / f"fixture-b-{uuid4()}.mp4"
    sha_a = _make_synthetic_clip(tmp_a, color="blue", freq_hz=440, duration_s=3)
    sha_b = _make_synthetic_clip(tmp_b, color="red", freq_hz=880, duration_s=3)
    clip_a = tmp_a.replace(sources / f"{sha_a}.mp4")
    clip_b = tmp_b.replace(sources / f"{sha_b}.mp4")

    client.table("editorial_media_assets").insert(
        [
            {
                "release_id": rel_a,
                "asset_sha256": sha_a,
                "byte_size": clip_a.stat().st_size,
                "render_grant_ref": "grant-render-a",
            },
            {
                "release_id": rel_b,
                "asset_sha256": sha_b,
                "byte_size": clip_b.stat().st_size,
                "render_grant_ref": "grant-render-b",
            },
            {
                "release_id": rel_unlocated,
                "asset_sha256": sha_a,
                "byte_size": clip_a.stat().st_size,
                "render_grant_ref": "grant-render-unlocated",
            },
        ]
    ).execute()

    def workbench(actor: str, scope: str = tenant) -> TestClient:
        app = FastAPI()
        app.include_router(editorial.router)
        app.dependency_overrides[editorial._require_admin] = lambda: {
            "sub": actor,
            "tenant_id": scope,
        }
        app.dependency_overrides[editorial.get_container_async] = lambda: SimpleNamespace(
            telemetry_sink=SimpleNamespace(client=client)
        )
        return TestClient(app)

    with workbench(author) as http:
        created = http.post(
            "/api/editorial/projects", json={"title": "Witness & Stillness", "topic": "Stillness"}
        )
        assert created.status_code == 201, created.text
        project_id = created.json()["project_id"]
        path = f"/api/editorial/projects/{project_id}"
        attached = http.post(
            f"{path}/script",
            json={
                "title": "Witness & Stillness",
                "topic": "Stillness",
                "blocks": [
                    {
                        "block_id": "b1",
                        "block_type": "exact_quote",
                        "text": quote_a,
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
                    {
                        "block_id": "b3",
                        "block_type": "exact_quote",
                        "text": quote_unlocated,
                        "teacher_attributed": "preethaji",
                        "evidence_ids": [ev_unlocated],
                    },
                ],
            },
        )
        assert attached.status_code == 200, attached.text
        script_v1 = attached.json()["script"]

    with workbench(reviewer) as http:
        approved = http.post(
            f"{path}/approve",
            json={"script_id": script_v1["script_id"], "notes": "Approved multi-clip script"},
        )
        assert approved.status_code == 200, approved.text

        renders_url = f"{path}/renders"
        # Range outside approved canonical span bounds fails server-side check.
        out_of_range = http.post(
            renders_url,
            json={
                "script_id": script_v1["script_id"],
                "segments": [
                    {"evidence_id": ev_a, "start_time_ms": 100, "end_time_ms": 1200},
                    {"evidence_id": ev_b, "start_time_ms": 500, "end_time_ms": 2000},
                ],
            },
        )
        assert out_of_range.status_code == 422
        missing_coords = http.post(
            renders_url,
            json={
                "script_id": script_v1["script_id"],
                "segments": [
                    {"evidence_id": ev_a},
                    {"evidence_id": ev_unlocated, "start_time_ms": 250, "end_time_ms": 750},
                ],
            },
        )
        assert missing_coords.status_code == 422
        assert (
            client.rpc(
                "resolve_editorial_render_sequence",
                {
                    "p_project": project_id,
                    "p_tenant": tenant,
                    "p_corpus": settings.default_corpus_id,
                    "p_script": script_v1["script_id"],
                    "p_segments": [
                        {"evidence_id": ev_a, "start_time_ms": 250},
                        {"evidence_id": ev_b},
                    ],
                    "p_use": "render",
                },
            )
            .execute()
            .data
            is None
        )

        # Stale/unapproved script_id is rejected.
        stale_script = http.post(
            renders_url,
            json={
                "script_id": "stale-script-id",
                "segments": [
                    {"evidence_id": ev_a, "start_time_ms": 250, "end_time_ms": 1250},
                    {"evidence_id": ev_b, "start_time_ms": 500, "end_time_ms": 2000},
                ],
            },
        )
        assert stale_script.status_code == 422

        ordered_payload = {
            "script_id": script_v1["script_id"],
            "segments": [
                {"evidence_id": ev_a, "start_time_ms": 250, "end_time_ms": 1250},
                {"evidence_id": ev_b, "start_time_ms": 500, "end_time_ms": 2000},
            ],
        }
        enqueued = http.post(renders_url, json=ordered_payload)
        assert enqueued.status_code == 202, enqueued.text
        job = enqueued.json()
        assert job["job_kind"] == "sequence"
        assert job["segment_count"] == 2
        assert set(job["segments"][0]) == {
            "position",
            "evidence_id",
            "start_time_ms",
            "end_time_ms",
            "duration_ms",
            "output_start_ms",
            "output_end_ms",
        }
        assert [s["evidence_id"] for s in job["segments"]] == [ev_a, ev_b]
        assert [(s["output_start_ms"], s["output_end_ms"]) for s in job["segments"]] == [
            (0, 1000),
            (1000, 2500),
        ]

        # Idempotent re-enqueue returns the exact same job without duplicate publication.
        assert http.post(renders_url, json=ordered_payload).json()["id"] == job["id"]

        # Distinct clip order produces a distinct sequence job (bound to exact clip order).
        reversed_payload = {
            "script_id": script_v1["script_id"],
            "segments": [
                {"evidence_id": ev_b, "start_time_ms": 500, "end_time_ms": 2000},
                {"evidence_id": ev_a, "start_time_ms": 250, "end_time_ms": 1250},
            ],
        }
        reversed_job = http.post(renders_url, json=reversed_payload)
        assert reversed_job.status_code == 202
        assert reversed_job.json()["id"] != job["id"]
        assert reversed_job.json()["sequence_digest"] != job["sequence_digest"]

        # Simulate interrupted worker holding lease on ordered job, then expire lease and drain via Celery.
        claimed = client.rpc("claim_editorial_render", {}).execute().data[0]
        assert claimed["id"] == job["id"]
        client.table("editorial_media_jobs").update({"lease_until": "2000-01-01T00:00:00Z"}).eq(
            "id", job["id"]
        ).execute()

        assert drain_editorial_render.delay().get(timeout=60) == "completed"
        assert drain_editorial_render.delay().get(timeout=60) == "completed"

        listed = http.get(renders_url).json()["renders"]
        completed = next(item for item in listed if item["id"] == job["id"])
        assert completed["state"] == "completed"
        assert completed["attempts"] == 2
        assert [
            (
                s["position"],
                s["evidence_id"],
                s["start_time_ms"],
                s["end_time_ms"],
                s["output_start_ms"],
                s["output_end_ms"],
            )
            for s in completed["segments"]
        ] == [
            (0, ev_a, 250, 1250, 0, 1000),
            (1, ev_b, 500, 2000, 1000, 2500),
        ]

        # Preview requires preview_grant_ref on BOTH releases.
        artifact_url = f"{renders_url}/{job['id']}/artifact"
        assert http.get(artifact_url).status_code == 422
        client.table("editorial_media_assets").update({"preview_grant_ref": "grant-preview-a"}).eq(
            "release_id", rel_a
        ).execute()
        assert http.get(artifact_url).status_code == 422
        client.table("editorial_media_assets").update({"preview_grant_ref": "grant-preview-b"}).eq(
            "release_id", rel_b
        ).execute()

        downloaded = http.get(artifact_url)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.headers["cache-control"] == "private, no-store"
        out_mp4 = tmp_path / "sequence-ab.mp4"
        out_mp4.write_bytes(downloaded.content)

        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-of",
                "json",
                "-show_streams",
                "-show_format",
                str(out_mp4),
            ],
            capture_output=True,
            check=True,
        )
        meta = json.loads(probe.stdout)
        streams = {s["codec_type"]: s for s in meta["streams"]}
        assert streams["video"]["codec_name"] == "h264"
        assert streams["audio"]["codec_name"] == "aac"
        assert abs(float(meta["format"]["duration"]) - 2.5) <= 0.15

        # Verify actual rendered clip order: blue segment [0.0s..1.0s], then red segment [1.0s..2.5s].
        r0, g0, b0 = _sample_frame_rgb(out_mp4, 0.45)
        r1, g1, b1 = _sample_frame_rgb(out_mp4, 1.65)
        assert b0 > r0 + 100 and b0 > g0 + 100, f"Expected blue in segment 0, got {(r0, g0, b0)}"
        assert r1 > b1 + 100 and r1 > g1 + 100, f"Expected red in segment 1, got {(r1, g1, b1)}"

        # Verify source-backed captions on the real multi-clip sequence:
        # Segment 0 (ev_a clipped [250..1250]) has cue-backed cues aligned at 0..500ms & 500..1000ms.
        # Segment 1 (ev_b clipped [500..2000]) has passage-level timestamps only -> missing coverage surfaced.
        captions_url = f"{renders_url}/{job['id']}/captions"
        vtt_res = http.get(captions_url)
        assert vtt_res.status_code == 200, vtt_res.text
        assert vtt_res.headers["x-caption-status"] == "partial"
        assert "00:00:00.000 --> 00:00:00.500" in vtt_res.text
        assert "Observe without division" in vtt_res.text
        assert "00:00:00.500 --> 00:00:01.000" in vtt_res.text
        assert "and inner noise settles." in vtt_res.text
        assert quote_b not in vtt_res.text
        assert str(directory) not in vtt_res.text

        cap_manifest = http.get(f"{captions_url}?format=json").json()
        assert cap_manifest["caption_status"] == "partial"
        assert cap_manifest["segments"][0]["evidence_id"] == ev_a
        assert cap_manifest["segments"][0]["source_id"] == src_a
        assert cap_manifest["segments"][0]["caption_coverage"] == "cue_backed"
        assert cap_manifest["segments"][1]["caption_coverage"] == "missing"
        assert cap_manifest["segments"][1]["missing_ranges"] == [
            {
                "source_start_time_ms": 500,
                "source_end_time_ms": 2000,
                "output_start_ms": 1000,
                "output_end_ms": 2500,
            }
        ]

        # Full-passage sequence: ev_b without sub-cues gets a passage-level cue aligned at the boundary.
        full_payload = {
            "script_id": script_v1["script_id"],
            "segments": [
                {"evidence_id": ev_a, "start_time_ms": 200, "end_time_ms": 2200},
                {"evidence_id": ev_b, "start_time_ms": 300, "end_time_ms": 2500},
            ],
        }
        full_job = http.post(renders_url, json=full_payload).json()
        assert drain_editorial_render.delay().get(timeout=60) == "completed"
        # Drain reversed_job too if still queued so claim queue stays deterministic.
        full_vtt = http.get(f"{renders_url}/{full_job['id']}/captions").text
        assert "00:00:02.000 --> 00:00:04.200" in full_vtt
        assert quote_b in full_vtt

        # Cross-tenant artifact and caption isolation.
        with workbench(str(uuid4()), f"{tenant}-other") as outsider:
            assert outsider.get(artifact_url).status_code == 404
            assert outsider.get(captions_url).status_code == 404

        # In-flight render invalidation: enqueue a second ordered sequence, claim it,
        # withdraw one segment before completion, and confirm finish_editorial_render
        # marks the job invalidated and never publishes an artifact.
        inflight_payload = {
            "script_id": script_v1["script_id"],
            "segments": [
                {"evidence_id": ev_a, "start_time_ms": 260, "end_time_ms": 1260},
                {"evidence_id": ev_b, "start_time_ms": 510, "end_time_ms": 2010},
            ],
        }
        inflight_resp = http.post(renders_url, json=inflight_payload)
        assert inflight_resp.status_code == 202, inflight_resp.text
        inflight_id = inflight_resp.json()["id"]
        claimed_inflight = client.rpc("claim_editorial_render", {}).execute().data[0]
        # Note: reversed_job may sit ahead in FIFO; claim until inflight_id is claimed.
        while claimed_inflight["id"] != inflight_id:
            claimed_inflight = client.rpc("claim_editorial_render", {}).execute().data[0]

        # Withdrawing ONE segment revokes completed preview (video + captions),
        # invalidates in-flight completion, and blocks new sequence renders.
        client.rpc(
            "withdraw_evidence_release",
            {"p_release_id": rel_b, "p_reason": "segment b withdrawn"},
        ).execute()

        from services.editorial.media_render import EditorialMediaStore
        from services.editorial.media_retention import (
            EditorialMediaRetentionPolicy,
            run_editorial_media_retention,
        )

        media_store = EditorialMediaStore(client)
        assert media_store.finish(claimed_inflight, digest="0" * 64) is False
        invalidated_row = media_store.get_job(project_id, tenant, inflight_id)
        assert invalidated_row is not None
        assert invalidated_row["state"] == "invalidated"
        assert invalidated_row["failure_code"] == "source_changed"
        assert invalidated_row["artifact_token"] is None
        assert http.get(f"{renders_url}/{inflight_id}/artifact").status_code == 422
        assert http.get(f"{renders_url}/{inflight_id}/captions").status_code == 422

        assert http.get(artifact_url).status_code == 422
        assert http.get(captions_url).status_code == 422
        assert http.get(f"{captions_url}?format=json").status_code == 422
        assert http.get(f"{captions_url}?format=srt").status_code == 422
        blocked = http.post(
            renders_url,
            json={
                "script_id": script_v1["script_id"],
                "segments": [
                    {"evidence_id": ev_a, "start_time_ms": 300, "end_time_ms": 1100},
                    {"evidence_id": ev_b, "start_time_ms": 600, "end_time_ms": 1800},
                ],
            },
        )
        assert blocked.status_code == 422

        # Workstream B: verify dry-run + live artifact retention in the disposable root.
        # Keep an authorized playable single-clip job (using rel_a) + active lease + unrelated file + outside symlink.
        single_payload = {"script_id": script_v1["script_id"], "evidence_id": ev_a}
        playable_single = http.post(renders_url, json=single_payload).json()
        assert drain_editorial_render.delay().get(timeout=60) == "completed"
        client.table("editorial_media_assets").update(
            {"preview_grant_ref": "grant-preview-a-keep"}
        ).eq("release_id", rel_a).execute()
        assert http.get(f"{renders_url}/{playable_single['id']}/artifact").status_code == 200

        # Active lease job on ev_a (different range sequence with ev_a + ev_a) stays protected.
        lease_seq = http.post(
            renders_url,
            json={
                "script_id": script_v1["script_id"],
                "segments": [
                    {"evidence_id": ev_a, "start_time_ms": 200, "end_time_ms": 1200},
                    {"evidence_id": ev_a, "start_time_ms": 1200, "end_time_ms": 2200},
                ],
            },
        ).json()
        claimed_lease = client.rpc("claim_editorial_render", {}).execute().data[0]
        assert claimed_lease["id"] == lease_seq["id"]
        lease_staging = directory / "artifacts" / lease_seq["id"] / "render-active-lease"
        lease_staging.mkdir(parents=True, exist_ok=True)
        (lease_staging / "clip.mp4").write_bytes(b"active")

        # Orphan staging dir from a simulated worker restart on invalidated job.
        orphan_staging = directory / "artifacts" / inflight_id / "render-crashed1"
        orphan_staging.mkdir(parents=True, exist_ok=True)
        (orphan_staging / "part.mp4").write_bytes(b"orphan")

        unrelated_file = directory / "artifacts" / "unrelated-note.txt"
        unrelated_file.write_text("keep", encoding="utf-8")
        outside_file = tmp_path / "outside-keep.txt"
        outside_file.write_text("do-not-touch", encoding="utf-8")
        escape_link = directory / "artifacts" / job["id"] / "escape-link"
        escape_link.symlink_to(outside_file)

        dry = run_editorial_media_retention(
            media_store,
            directory,
            policy=EditorialMediaRetentionPolicy(enabled=True, staging_orphan_grace_seconds=0),
            dry_run=True,
        )
        assert dry["counts"]["deleted"] == 0
        assert dry["counts"]["eligible"] >= 4  # withdrawn job + full_job + orphan staging
        assert (directory / "artifacts" / job["id"]).exists()

        live = run_editorial_media_retention(
            media_store,
            directory,
            policy=EditorialMediaRetentionPolicy(enabled=True, staging_orphan_grace_seconds=0),
            dry_run=False,
        )
        assert live["status"] == "ok"
        assert live["counts"]["deleted"] >= 4
        assert not orphan_staging.exists()
        assert not (directory / "artifacts" / job["id"]).exists() or not any(
            p.suffix in (".mp4", ".vtt") for p in (directory / "artifacts" / job["id"]).iterdir()
        )
        assert lease_staging.exists()
        assert unrelated_file.exists()
        assert outside_file.exists()
        assert clip_a.exists() and clip_b.exists()
        # Playable single-clip video & captions remain intact and servable.
        assert http.get(f"{renders_url}/{playable_single['id']}/artifact").status_code == 200
        assert http.get(f"{renders_url}/{playable_single['id']}/captions").status_code == 200
        # Audit log & job records remain preserved in Postgres.
        assert len(http.get(path).json()["audit_log"]) >= 3
        assert media_store.get_job(project_id, tenant, job["id"]) is not None
        # Repeat run is idempotent.
        repeat = run_editorial_media_retention(
            media_store,
            directory,
            policy=EditorialMediaRetentionPolicy(enabled=True, staging_orphan_grace_seconds=0),
            dry_run=False,
        )
        assert repeat["counts"]["deleted"] == 0
