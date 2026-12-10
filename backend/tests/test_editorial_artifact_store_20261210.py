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

    def put_object(self, *, Bucket, Key, Body, ContentType=None):  # noqa: N803 (boto3 names)
        if self.fail_put:
            raise RuntimeError("boom")
        self.objects[Key] = Body.read()

    def get_object(self, *, Bucket, Key):  # noqa: N803
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, *, Bucket, Key):  # noqa: N803
        self.objects.pop(Key, None)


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
