"""Editorial artifact store seam: local default unchanged, S3 (Railway bucket) shared path.

Why: on Railway the Celery worker renders and the API serves, in separate services, and a volume
attaches to one service only. Owner decision 2026-12-10: share artifacts through an S3-compatible
bucket. These tests pin that (a) `local` behaves exactly as before, (b) with `s3` the worker
uploads on render completion and the API downloads + sha256-verifies before serving, with the
grant/state gate in EditorialMediaStore still running first, and (c) `s3` without a bucket fails
closed and loud (task returns "disabled" and logs the reason).

What is real: run_one_render control flow, EditorialMediaStore authorization and integrity checks,
the artifact-store adapters, real files in tmp_path. What is fixture-backed: the S3 client (an
in-memory fake with put_object/get_object/delete_object), the Supabase store stubs, ffmpeg and
caption writing. No bucket, network or media is touched; the real bucket is the owner's step.
"""

from __future__ import annotations

import hashlib
import io
import logging
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.config import settings
from services.editorial import artifact_store, media_render
from services.editorial.artifact_store import (
    ArtifactStoreError,
    LocalArtifactStore,
    S3ArtifactStore,
    artifact_store_problem,
    get_artifact_store,
    log_status,
    release_fetched,
)
from services.editorial.media_render import (
    EditorialMediaStore,
    MediaRenderDenied,
    MediaRenderUnavailable,
)
from tasks import editorial_media_tasks


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_put = False
        self.mtimes: dict[str, datetime] = {}
        self.page_size = 2  # small pages so the ContinuationToken loop is exercised

    def put_object(self, *, Bucket, Key, Body, ContentType=None):  # noqa: N803 (boto3 names)
        if self.fail_put:
            raise RuntimeError("boom")
        self.objects[Key] = Body.read()
        self.mtimes.setdefault(Key, datetime.now(UTC))

    def get_object(self, *, Bucket, Key):  # noqa: N803
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, *, Bucket, Key):  # noqa: N803
        self.objects.pop(Key, None)

    def list_objects_v2(self, *, Bucket, Prefix="", ContinuationToken=None):  # noqa: N803
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start : start + self.page_size]
        more = start + self.page_size < len(keys)
        out: dict = {
            "Contents": [
                {
                    "Key": k,
                    "Size": len(self.objects[k]),
                    "LastModified": self.mtimes.get(k, datetime.now(UTC)),
                }
                for k in page
            ],
            "IsTruncated": more,
        }
        if more:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out


def _job() -> dict:
    return {
        "id": str(uuid4()),
        "delivery_token": str(uuid4()),
        "job_kind": "clip",
        "asset_sha256": "x",
    }


def _stub_render(monkeypatch, store, job, *, write_files: bool = True):
    monkeypatch.setattr(store, "claim", lambda: job)
    monkeypatch.setattr(store, "resolve", lambda j, use: {"asset_sha256": "x"})
    monkeypatch.setattr(store, "finish", lambda j, **kw: True)
    monkeypatch.setattr(
        media_render, "build_caption_bundle", lambda j, s: {"caption_status": "ok", "cue_count": 1}
    )

    def render_clip(source, root, artifact, job_id, checkpoint):
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(b"mp4-bytes")
        return hashlib.sha256(b"mp4-bytes").hexdigest()

    def write_caps(bundle, vtt, manifest):
        vtt.write_bytes(b"WEBVTT")
        manifest.write_bytes(b"{}")
        return "capdigest"

    monkeypatch.setattr(media_render, "_render_clip", render_clip)
    monkeypatch.setattr(media_render, "write_caption_artifacts", write_caps)


def _use_s3(monkeypatch, fake: FakeS3) -> None:
    monkeypatch.setattr(media_render, "get_artifact_store", lambda: S3ArtifactStore("bkt", fake))


def test_local_default_is_unchanged(monkeypatch, tmp_path: Path):
    assert settings.editorial_artifact_store == "local"
    assert isinstance(get_artifact_store(), LocalArtifactStore)
    store, job = EditorialMediaStore(Mock()), _job()
    _stub_render(monkeypatch, store, job)
    assert media_render.run_one_render(store, tmp_path) == "completed"
    # Files stay exactly where the render wrote them, and readers open them in place.
    mp4 = media_render._artifact_path(tmp_path, job, job["delivery_token"])
    assert mp4.read_bytes() == b"mp4-bytes"
    assert (
        LocalArtifactStore().fetch(tmp_path, f"artifacts/{job['id']}/{job['delivery_token']}.mp4")
        == mp4
    )


def test_s3_uploads_on_render_complete_and_drops_staging(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    store, job = EditorialMediaStore(Mock()), _job()
    _stub_render(monkeypatch, store, job)
    assert media_render.run_one_render(store, tmp_path) == "completed"
    base = f"artifacts/{job['id']}/{job['delivery_token']}"
    assert set(fake.objects) == {f"{base}.mp4", f"{base}.vtt", f"{base}.captions.json"}
    assert fake.objects[f"{base}.mp4"] == b"mp4-bytes"
    assert not (tmp_path / "artifacts" / job["id"] / f"{job['delivery_token']}.mp4").exists()


def test_s3_upload_failure_fails_the_job_and_leaves_nothing(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    fake.fail_put = True
    _use_s3(monkeypatch, fake)
    store, job = EditorialMediaStore(Mock()), _job()
    _stub_render(monkeypatch, store, job)
    finish = Mock(return_value=True)
    monkeypatch.setattr(store, "finish", finish)
    assert media_render.run_one_render(store, tmp_path) == "retry_or_failed"
    assert finish.call_args.kwargs["failure"] == "artifact_validation_failed"
    assert fake.objects == {}
    assert not list((tmp_path / "artifacts").rglob("*.mp4"))


def _completed_job(fake: FakeS3, payload: bytes = b"mp4-bytes") -> dict:
    job = {
        "id": str(uuid4()),
        "artifact_token": str(uuid4()),
        "state": "completed",
        "job_kind": "clip",
        "asset_sha256": "a" * 64,
        "artifact_sha256": hashlib.sha256(b"mp4-bytes").hexdigest(),
    }
    fake.objects[f"artifacts/{job['id']}/{job['artifact_token']}.mp4"] = payload
    return job


def test_s3_download_is_verified_and_released(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    job = _completed_job(fake)
    store = EditorialMediaStore(Mock())
    monkeypatch.setattr(store, "resolve", lambda j, use: {"asset_sha256": "a" * 64})
    path = store.authorized_artifact(job, tmp_path)
    assert path.read_bytes() == b"mp4-bytes"
    assert path.parent == Path(tempfile.gettempdir())
    release_fetched(path)
    assert not path.exists()


def test_s3_denied_job_never_touches_the_bucket(monkeypatch, tmp_path: Path):
    # The grant/state gate runs before any download, so a withdrawn or incomplete job (and a
    # job_id from another tenant, which get_job filters out in the route) never reads the bucket.
    fake = FakeS3()
    fake.get_object = Mock(side_effect=AssertionError("bucket read before authorization"))
    _use_s3(monkeypatch, fake)
    job = _completed_job(fake)
    store = EditorialMediaStore(Mock())
    monkeypatch.setattr(store, "resolve", lambda j, use: {"asset_sha256": "different"})
    with pytest.raises(MediaRenderDenied):
        store.authorized_artifact(job, tmp_path)
    with pytest.raises(MediaRenderDenied):
        store.authorized_artifact({**job, "state": "queued"}, tmp_path)


def test_s3_tampered_object_is_refused_and_temp_removed(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    job = _completed_job(fake, payload=b"tampered")
    store = EditorialMediaStore(Mock())
    monkeypatch.setattr(store, "resolve", lambda j, use: {"asset_sha256": "a" * 64})
    before = set(Path(tempfile.gettempdir()).glob("editorial-artifact-*"))
    with pytest.raises(MediaRenderUnavailable):
        store.authorized_artifact(job, tmp_path)
    assert set(Path(tempfile.gettempdir()).glob("editorial-artifact-*")) == before


def test_s3_missing_object_is_unavailable(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    job = _completed_job(fake)
    fake.objects.clear()
    store = EditorialMediaStore(Mock())
    monkeypatch.setattr(store, "resolve", lambda j, use: {"asset_sha256": "a" * 64})
    with pytest.raises(MediaRenderUnavailable):
        store.authorized_artifact(job, tmp_path)


def test_s3_without_bucket_fails_closed_and_loud(monkeypatch, caplog):
    monkeypatch.setattr(settings, "editorial_artifact_store", "s3")
    monkeypatch.setattr(settings, "editorial_s3_bucket", "")
    monkeypatch.setattr(settings, "editorial_media_root", "/media")
    assert artifact_store_problem(settings) == "editorial_s3_bucket_unset"
    with pytest.raises(ArtifactStoreError):
        get_artifact_store(settings)
    monkeypatch.setattr("tasks.celery_metrics._get_client", Mock(side_effect=OSError("no redis")))
    with caplog.at_level(logging.WARNING):
        assert editorial_media_tasks.drain_editorial_render() == "disabled"
    assert "editorial_s3_bucket_unset" in caplog.text
    cleanup = editorial_media_tasks.cleanup_editorial_media_artifacts(dry_run=True)
    assert cleanup["status"] == "disabled" and cleanup["reason"] == "editorial_s3_bucket_unset"
    with pytest.raises(MediaRenderUnavailable):
        media_render.editorial_serving_root()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        log_status(logging.getLogger("t"), settings)
    assert "DISABLED" in caplog.text


def test_boot_status_names_the_store_when_configured(monkeypatch, caplog):
    cfg = SimpleNamespace(
        editorial_artifact_store="s3", editorial_s3_bucket="b", editorial_s3_region="auto"
    )
    with caplog.at_level(logging.INFO):
        log_status(logging.getLogger("t"), cfg)
    assert "s3" in caplog.text and "region=auto" in caplog.text
    assert artifact_store.artifact_store_problem(cfg) is None


# --- follow-up 2026-12-10: sources, bucket retention, captions on their own, route tenancy ----


def _put_source(fake: FakeS3, payload: bytes = b"source-bytes") -> str:
    sha = hashlib.sha256(payload).hexdigest()
    fake.objects[f"sources/{sha}.mp4"] = payload
    return sha


def test_s3_source_is_read_through_the_store_and_sha_verified(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    sha = _put_source(fake)
    build = tmp_path / "build"
    build.mkdir()
    # The worker disk has NO sources/ dir at all: bytes must come from the bucket.
    snap = media_render._snapshot_verified_source(
        sha, len(b"source-bytes"), tmp_path, build, {}, deadline=media_render.monotonic() + 30
    )
    assert snap.read_bytes() == b"source-bytes"
    assert not list(Path(tempfile.gettempdir()).glob("editorial-artifact-*.mp4"))  # released


def test_s3_source_with_wrong_bytes_is_refused(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    sha = _put_source(fake)
    fake.objects[f"sources/{sha}.mp4"] = b"swapped-bytes"  # same size class, different digest
    build = tmp_path / "build"
    build.mkdir()
    with pytest.raises(ValueError):
        media_render._snapshot_verified_source(
            sha, len(b"swapped-bytes"), tmp_path, build, {}, deadline=media_render.monotonic() + 30
        )


def test_s3_missing_source_fails_the_job_not_the_worker(monkeypatch, tmp_path: Path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    build = tmp_path / "build"
    build.mkdir()
    with pytest.raises(OSError):  # ArtifactStoreError is an OSError: run_one_render fails the job
        media_render._snapshot_verified_source(
            "b" * 64, 3, tmp_path, build, {}, deadline=media_render.monotonic() + 30
        )


def test_local_source_still_read_from_media_root(tmp_path: Path):
    payload = b"local-source"
    sha = hashlib.sha256(payload).hexdigest()
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / f"{sha}.mp4").write_bytes(payload)
    build = tmp_path / "build"
    build.mkdir()
    snap = media_render._snapshot_verified_source(
        sha, len(payload), tmp_path, build, {}, deadline=media_render.monotonic() + 30
    )
    assert snap.read_bytes() == payload
    assert (tmp_path / "sources" / f"{sha}.mp4").exists()  # local source never deleted


def _caption_job(fake: FakeS3, *, put_video: bool) -> tuple[dict, dict]:
    from services.editorial.media_captions import build_caption_bundle, write_caption_artifacts

    job = {
        "id": str(uuid4()),
        "project_id": str(uuid4()),
        "tenant_id": "oneness",
        "corpus_id": "default",
        "script_id": "scr-1",
        "evidence_id": "ev-1",
        "job_kind": "single",
        "asset_sha256": "a" * 64,
        "state": "completed",
        "artifact_token": str(uuid4()),
        "artifact_sha256": hashlib.sha256(b"mp4-bytes").hexdigest(),
    }
    resolved = {
        "evidence_id": "ev-1",
        "source_id": "src-1",
        "teacher_id": "preethaji",
        "language": "en",
        "text": "Be still.",
        "start_time": 0.0,
        "end_time": 2.0,
        "asset_sha256": "a" * 64,
        "caption_cues": [],
    }
    work = Path(tempfile.mkdtemp())
    vtt, man = work / "c.vtt", work / "c.captions.json"
    job["caption_sha256"] = write_caption_artifacts(build_caption_bundle(job, resolved), vtt, man)
    base = f"artifacts/{job['id']}/{job['artifact_token']}"
    fake.objects[f"{base}.vtt"] = vtt.read_bytes()
    fake.objects[f"{base}.captions.json"] = man.read_bytes()
    if put_video:
        fake.objects[f"{base}.mp4"] = b"mp4-bytes"
    return job, resolved


def test_s3_captions_verified_on_their_own_without_fetching_the_video(monkeypatch, tmp_path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    job, resolved = _caption_job(fake, put_video=False)  # no mp4 object exists at all
    store = EditorialMediaStore(Mock())
    monkeypatch.setattr(store, "resolve", lambda j, use: resolved)
    vtt, manifest = store.authorized_captions(job, tmp_path)
    assert vtt.read_bytes().startswith(b"WEBVTT")
    assert manifest["cues"][0]["text"] == "Be still."
    release_fetched(vtt)


def test_s3_captions_denied_without_grant_and_tampered_vtt_refused(monkeypatch, tmp_path):
    fake = FakeS3()
    _use_s3(monkeypatch, fake)
    job, resolved = _caption_job(fake, put_video=False)
    store = EditorialMediaStore(Mock())
    monkeypatch.setattr(store, "resolve", lambda j, use: None)
    with pytest.raises(MediaRenderDenied):
        store.authorized_captions(job, tmp_path)
    monkeypatch.setattr(store, "resolve", lambda j, use: resolved)
    fake.objects[f"artifacts/{job['id']}/{job['artifact_token']}.vtt"] = b"WEBVTT\n\ntampered"
    before = set(Path(tempfile.gettempdir()).glob("editorial-artifact-*"))
    with pytest.raises(MediaRenderUnavailable):
        store.authorized_captions(job, tmp_path)
    assert set(Path(tempfile.gettempdir()).glob("editorial-artifact-*")) == before


# --- bucket retention ------------------------------------------------------------------------

_OLD = datetime.now(UTC) - timedelta(days=30)


def _bucket_obj(fake: FakeS3, job_id: str, token: str, ext: str = "mp4", *, age: datetime = _OLD):
    key = f"artifacts/{job_id}/{token}.{ext}"
    fake.objects[key] = b"x" * 10
    fake.mtimes[key] = age
    return key


def _retention_store(states: dict) -> Mock:
    m = Mock()
    m.retention_states = lambda ids: {i: states[i] for i in ids if i in states}
    return m


def test_s3_retention_deletes_expired_bucket_objects_only_when_enabled(monkeypatch):
    from services.editorial.media_retention import (
        EditorialMediaRetentionPolicy,
        run_editorial_media_retention_s3,
    )

    fake = FakeS3()
    s3 = S3ArtifactStore("bkt", fake)
    expired, live, unmanaged = str(uuid4()), str(uuid4()), str(uuid4())
    tok = str(uuid4())
    k_exp = [_bucket_obj(fake, expired, tok, e) for e in ("mp4", "vtt", "captions.json")]
    k_live = _bucket_obj(fake, live, tok)
    k_un = _bucket_obj(fake, unmanaged, tok)
    fake.objects["artifacts/not-a-job/readme.txt"] = b"keep"
    states = {
        expired: {"state": "completed", "artifact_token": tok},
        live: {"state": "rendering", "delivery_token": tok, "lease_active": True},
    }
    store = _retention_store(states)
    on = EditorialMediaRetentionPolicy(enabled=True, completed_ttl_seconds=3600)

    dry = run_editorial_media_retention_s3(store, s3, policy=on, dry_run=True)
    assert dry["counts"]["eligible"] == 3 and dry["counts"]["deleted"] == 0
    assert all(k in fake.objects for k in k_exp)

    off = EditorialMediaRetentionPolicy(enabled=False, completed_ttl_seconds=3600)
    res = run_editorial_media_retention_s3(store, s3, policy=off, dry_run=False)
    assert res["status"] == "disabled" and all(k in fake.objects for k in k_exp)

    res = run_editorial_media_retention_s3(store, s3, policy=on, dry_run=False)
    assert res["counts"]["deleted"] == 3 and res["bytes_reclaimed"] == 30
    assert not any(k in fake.objects for k in k_exp)
    assert k_live in fake.objects and k_un in fake.objects  # leased / unmanaged are kept
    assert "artifacts/not-a-job/readme.txt" in fake.objects
    assert not any(k.startswith("sources/") for k in fake.objects)


def test_s3_retention_rechecks_state_before_deleting(monkeypatch):
    from services.editorial.media_retention import (
        EditorialMediaRetentionPolicy,
        run_editorial_media_retention_s3,
    )

    fake = FakeS3()
    jid, tok = str(uuid4()), str(uuid4())
    key = _bucket_obj(fake, jid, tok)
    calls = iter(
        [
            {jid: {"state": "completed", "artifact_token": tok}},
            {jid: {"state": "completed", "artifact_token": tok, "preview_authorized": True}},
        ]
    )
    store = Mock()
    store.retention_states = lambda ids: next(calls)
    on = EditorialMediaRetentionPolicy(enabled=True, completed_ttl_seconds=3600)
    res = run_editorial_media_retention_s3(
        store, S3ArtifactStore("bkt", fake), policy=on, dry_run=False
    )
    assert res["counts"]["deleted"] == 0 and key in fake.objects


def test_cleanup_task_in_s3_mode_cleans_the_bucket_and_defaults_to_dry_run(monkeypatch, tmp_path):
    fake = FakeS3()
    monkeypatch.setattr(settings, "editorial_artifact_store", "s3")
    monkeypatch.setattr(settings, "editorial_s3_bucket", "bkt")
    monkeypatch.setattr(settings, "editorial_media_root", str(tmp_path))
    monkeypatch.setattr(settings, "editorial_media_retention_enabled", True)
    monkeypatch.setattr(settings, "editorial_media_completed_ttl_hours", 1)
    monkeypatch.setattr(
        artifact_store, "get_artifact_store", lambda s=None: S3ArtifactStore("bkt", fake)
    )
    monkeypatch.setattr("app.telemetry_db._get_client", Mock())
    jid, tok = str(uuid4()), str(uuid4())
    key = _bucket_obj(fake, jid, tok)
    monkeypatch.setattr(
        EditorialMediaStore,
        "retention_states",
        lambda self, ids: {jid: {"state": "completed", "artifact_token": tok}},
    )
    dry = editorial_media_tasks.cleanup_editorial_media_artifacts()  # default dry_run=True
    assert dry["bucket"]["dry_run"] is True and key in fake.objects
    real = editorial_media_tasks.cleanup_editorial_media_artifacts(dry_run=False)
    assert real["bucket"]["counts"]["deleted"] == 1 and key not in fake.objects


# --- route-level tenant / grant / signed-link behaviour on the s3 path -----------------------


def _s3_app(monkeypatch, fake: FakeS3, jobs: dict, grant: dict):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import editorial as api
    from app.dependencies import get_container_async

    monkeypatch.setattr(settings, "editorial_artifact_store", "s3")
    monkeypatch.setattr(settings, "editorial_s3_bucket", "bkt")
    monkeypatch.setattr(settings, "editorial_media_link_secret", "test-secret")
    _use_s3(monkeypatch, fake)

    store = EditorialMediaStore(Mock())
    # Mirrors the SQL filter .eq(project).eq(tenant).eq(id): another tenant/project => None.
    monkeypatch.setattr(
        store, "get_job", lambda project, tenant, jid: jobs.get((project, tenant, jid))
    )
    monkeypatch.setattr(store, "resolve", lambda j, use: grant["source"])
    monkeypatch.setattr(api, "_media_store", lambda container: store)

    app = FastAPI()
    app.include_router(api.router)

    async def admin(request=None):
        return {"id": "editor-1", "tenant_id": _TENANT["id"]}

    app.dependency_overrides[api._require_admin] = admin
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(telemetry_sink=None)
    return TestClient(app)


_TENANT = {"id": "tenant-a"}


def _route_fixture(monkeypatch):
    fake = FakeS3()
    job = _completed_job(fake)
    job["project_id"] = str(uuid4())
    jobs = {(job["project_id"], "tenant-a", job["id"]): job}
    grant = {"source": {"asset_sha256": "a" * 64}}
    _TENANT["id"] = "tenant-a"
    return fake, job, jobs, grant


def test_route_s3_download_serves_owner_tenant_and_releases_temp(monkeypatch):
    fake, job, jobs, grant = _route_fixture(monkeypatch)
    client = _s3_app(monkeypatch, fake, jobs, grant)
    r = client.get(f"/api/editorial/projects/{job['project_id']}/renders/{job['id']}/artifact")
    assert r.status_code == 200 and r.content == b"mp4-bytes"


def test_route_s3_other_tenant_gets_404_and_never_reads_bucket(monkeypatch):
    fake, job, jobs, grant = _route_fixture(monkeypatch)
    fake.get_object = Mock(side_effect=AssertionError("bucket read for another tenant"))
    client = _s3_app(monkeypatch, fake, jobs, grant)
    _TENANT["id"] = "tenant-b"
    for suffix in ("artifact", "captions"):
        r = client.get(f"/api/editorial/projects/{job['project_id']}/renders/{job['id']}/{suffix}")
        assert r.status_code == 404
    other_project = str(uuid4())
    r = client.get(f"/api/editorial/projects/{other_project}/renders/{job['id']}/artifact")
    assert r.status_code == 404


def test_route_s3_ungranted_project_is_denied_before_any_download(monkeypatch):
    fake, job, jobs, grant = _route_fixture(monkeypatch)
    fake.get_object = Mock(side_effect=AssertionError("bucket read without a grant"))
    grant["source"] = None  # grant withdrawn
    client = _s3_app(monkeypatch, fake, jobs, grant)
    base = f"/api/editorial/projects/{job['project_id']}/renders/{job['id']}"
    assert client.get(f"{base}/artifact").status_code == 422
    assert client.get(f"{base}/captions").status_code == 422


def test_route_s3_signed_link_respects_tenant_grant_and_store(monkeypatch):
    fake, job, jobs, grant = _route_fixture(monkeypatch)
    client = _s3_app(monkeypatch, fake, jobs, grant)
    base = f"/api/editorial/projects/{job['project_id']}/renders/{job['id']}"
    url = client.post(f"{base}/signed-link?kind=artifact").json()["url"]
    ok = client.get(url)
    assert ok.status_code == 200 and ok.content == b"mp4-bytes"  # served from the bucket
    # Tenant is inside the MAC: swapping it invalidates the link, and tenant-b has no such job.
    assert client.get(url.replace("tenant=tenant-a", "tenant=tenant-b")).status_code == 403
    # A grant withdrawn after minting is re-checked on fetch, before the bucket is read.
    grant["source"] = None
    fake.get_object = Mock(side_effect=AssertionError("bucket read without a grant"))
    assert client.get(url).status_code == 422
