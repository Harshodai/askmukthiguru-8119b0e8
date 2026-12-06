"""Spans and the "denied" counter on the editorial render and preview-authorization steps (26.9.3).

What is real: the OpenTelemetry SDK (in-memory exporter), the real prometheus_client registry, and
the real run_one_render / _authorize_preview control flow in services.editorial.media_render.

What is fixture-backed: the Supabase store (claim/resolve/finish are stubbed on a real
EditorialMediaStore), ffmpeg rendering and caption writing (stubbed), and Redis (mirror disabled).
No real media is rendered and no database is touched.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY

from services.editorial import media_render
from services.editorial.media_render import EditorialMediaStore, MediaRenderDenied


@pytest.fixture
def exporter(monkeypatch):
    # A private provider patched in per test: the global provider can be set only once per
    # process, and another test module sets it, so using the global would make the two collide.
    exp = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exp))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **k: provider.get_tracer(name))
    # The Redis mirror is best effort by design; keep it out of unit tests.
    monkeypatch.setattr("tasks.celery_metrics._get_client", Mock(side_effect=OSError("no redis")))
    return exp


def _denied_count() -> float:
    return (
        REGISTRY.get_sample_value(
            "guru_workflow_events_total", {"workflow": "editorial_render", "event": "denied"}
        )
        or 0.0
    )


def _names(exporter) -> list[str]:
    return [s.name for s in exporter.get_finished_spans()]


def test_run_one_render_emits_a_span_per_step(exporter, monkeypatch, tmp_path: Path):
    store = EditorialMediaStore(Mock())
    job = {"id": "j1", "delivery_token": "a" * 32, "job_kind": "clip", "asset_sha256": "x"}
    monkeypatch.setattr(store, "claim", lambda: job)
    monkeypatch.setattr(store, "resolve", lambda j, use: {"asset_sha256": "x"})
    monkeypatch.setattr(store, "finish", lambda j, **kw: True)
    monkeypatch.setattr(media_render, "_artifact_path", lambda *a: tmp_path / "v.mp4")
    monkeypatch.setattr(media_render, "_caption_vtt_path", lambda *a: tmp_path / "v.vtt")
    monkeypatch.setattr(media_render, "_caption_manifest_path", lambda *a: tmp_path / "v.json")
    monkeypatch.setattr(media_render, "_render_clip", lambda *a: "digest")
    monkeypatch.setattr(
        media_render,
        "build_caption_bundle",
        lambda j, s: {"caption_status": "ok", "cue_count": 1},
    )
    monkeypatch.setattr(media_render, "write_caption_artifacts", lambda *a: "capdigest")

    assert media_render.run_one_render(store, tmp_path) == "completed"
    assert _names(exporter) == [
        "editorial_render.claim",
        "editorial_render.delivery_token",
        "editorial_render.render",
        "editorial_render.caption",
        "editorial_render.finish",
    ]
    # The token value must never reach a span attribute.
    assert "a" * 32 not in str([dict(s.attributes) for s in exporter.get_finished_spans()])


def test_denied_preview_is_counted_and_spanned(exporter, tmp_path: Path):
    store = EditorialMediaStore(Mock())
    before = _denied_count()
    with pytest.raises(MediaRenderDenied):
        store.authorized_artifact({"state": "queued"}, tmp_path)
    assert _denied_count() == before + 1
    names = _names(exporter)
    assert "editorial_render.authorize_preview" in names
    assert "editorial_render.authorized_artifact" in names


def test_store_fault_is_not_counted_as_denial(exporter, monkeypatch, tmp_path: Path):
    store = EditorialMediaStore(Mock())
    before = _denied_count()
    job = {
        "state": "completed",
        "asset_sha256": "x",
        "artifact_token": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "artifact_sha256": "0" * 64,
        "id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        "project_id": "p",
        "tenant_id": "t",
        "corpus_id": "c",
        "script_id": "s",
        "evidence_id": "e",
    }
    monkeypatch.setattr(store, "resolve", lambda j, use: {"asset_sha256": "x"})
    with pytest.raises(media_render.MediaRenderUnavailable):
        store.authorized_artifact(job, tmp_path)
    assert _denied_count() == before


@pytest.mark.parametrize("kind,key", [("clip", "asset_sha256"), ("sequence", "sequence_digest")])
def test_preview_policy_rechecks_source_without_reading_media(monkeypatch, kind, key):
    store = EditorialMediaStore(Mock())
    job = {"state": "completed", "job_kind": kind, key: "current"}
    monkeypatch.setattr(media_render, "_sha256", Mock(side_effect=AssertionError("media read")))
    resolve = Mock(return_value={key: "current"})
    monkeypatch.setattr(store, "resolve", resolve)
    assert store.authorize_preview_policy(job) == {key: "current"}
    resolve.assert_called_once_with(job, "preview")
    resolve.return_value = None
    with pytest.raises(MediaRenderDenied):
        store.authorize_preview_policy(job)
    resolve.return_value = {key: "changed"}
    with pytest.raises(MediaRenderDenied):
        store.authorize_preview_policy(job)


@pytest.mark.asyncio
async def test_preview_authorization_endpoint_is_scoped_and_no_store(monkeypatch):
    from uuid import uuid4

    from app.api import editorial

    project_id, job_id = uuid4(), uuid4()
    store = Mock()
    store.get_job.return_value = {"state": "completed"}
    monkeypatch.setattr(editorial, "_media_store", lambda container: store)
    monkeypatch.setattr(editorial.TenantContext, "get", lambda: "tenant-a")
    response = await editorial.check_editorial_render_authorization(project_id, job_id, {}, Mock())
    assert response.status_code == 204
    assert response.headers["cache-control"] == "private, no-store"
    store.get_job.assert_called_once_with(str(project_id), "tenant-a", str(job_id))
    store.authorize_preview_policy.assert_called_once_with({"state": "completed"})
