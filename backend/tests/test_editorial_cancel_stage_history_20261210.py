"""Spec 12.3 cancel / lifecycle stage / append-only history / retention beat (2026-12-10)."""

import re
from pathlib import Path
from uuid import uuid4

from services.editorial.media_render import EditorialMediaStore, run_one_render
from tests.test_editorial_multi_clip_media_render import _StubClient

_MIG = (
    Path(__file__).resolve().parents[2]
    / "supabase/migrations/20261210120000_editorial_media_cancel_stage_history.sql"
)


def test_migration_shape():
    sql = _MIG.read_text()
    assert sql.startswith("-- REVERT:")
    assert "'cancelled'" in sql and "cancel_editorial_render" in sql
    for stage in ("validating", "approved", "materializing", "rendering", "quality_check"):
        assert f"'{stage}'" in sql
    assert "ENABLE ROW LEVEL SECURITY" in sql
    # append-only: service_role never gets UPDATE/DELETE on the history table
    grants = re.findall(r"GRANT ([A-Z, ]+) ON public\.editorial_media_job_events", sql)
    assert grants == ["SELECT"]
    assert "BEFORE UPDATE OR DELETE ON public.editorial_media_job_events" in sql
    assert "AFTER INSERT OR UPDATE ON public.editorial_media_jobs" in sql


def test_store_cancel_and_stage_call_rpcs():
    c = _StubClient()
    c.rpc_responses["cancel_editorial_render"] = True
    c.rpc_responses["set_editorial_render_stage"] = True
    store = EditorialMediaStore(c)
    assert store.cancel(project="p", tenant="t", job=str(uuid4()), actor="a") is True
    assert store.set_stage({"id": str(uuid4()), "delivery_token": str(uuid4())}, "rendering")
    assert [n for n, _ in c.rpc_calls] == ["cancel_editorial_render", "set_editorial_render_stage"]


def test_worker_stops_and_does_not_render_when_cancelled(tmp_path: Path):
    c = _StubClient()
    job_id = str(uuid4())
    c.rpc_responses["claim_editorial_render"] = [
        {
            "id": job_id,
            "project_id": str(uuid4()),
            "tenant_id": "t",
            "corpus_id": "c",
            "script_id": "s",
            "evidence_id": "ev",
            "job_kind": "clip",
            "delivery_token": str(uuid4()),
            "asset_sha256": "a" * 64,
        }
    ]
    c.rpc_responses["resolve_editorial_render_input"] = {"asset_sha256": "a" * 64}
    c.rpc_responses["set_editorial_render_stage"] = False  # cancelled while claimed
    c.rpc_responses["finish_editorial_render"] = False
    assert run_one_render(EditorialMediaStore(c), tmp_path) == "invalidated"
    names = [n for n, _ in c.rpc_calls]
    assert "set_editorial_render_stage" in names
    # cancelled -> never reports a digest as completed
    assert all(
        a.get("p_artifact_sha") is None for n, a in c.rpc_calls if n == "finish_editorial_render"
    )


def test_cancel_route_exists():
    from app.api.editorial import router

    paths = {(m, r.path) for r in router.routes for m in getattr(r, "methods", [])}
    assert ("POST", "/api/editorial/projects/{project_id}/renders/{job_id}/cancel") in paths


def test_retention_treats_cancelled_like_failed():
    from services.editorial.media_retention import (
        EditorialMediaRetentionPolicy,
        _classify_artifact_file,
    )

    ok, reason = _classify_artifact_file(
        token="t",
        age_s=10**9,
        job_state={"state": "cancelled"},
        policy=EditorialMediaRetentionPolicy(),
    )
    assert ok and reason == "job_failed"


def test_beat_schedules_cleanup_without_enabling_deletion():
    from celery_config import celery_app

    entry = next(
        e
        for e in celery_app.conf.beat_schedule.values()
        if e["task"] == "tasks.editorial_media_tasks.cleanup_editorial_media_artifacts"
    )
    # dry_run=False is safe: the retention policy itself returns "disabled" unless the flag is on.
    assert entry["kwargs"] == {"dry_run": False}
