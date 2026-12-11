"""Scheduled playlist work must remain governed across Celery chord workers."""

from __future__ import annotations

from unittest.mock import Mock

import pytest


@pytest.fixture(autouse=True)
def synthetic_playlist_without_network(monkeypatch):
    # These chord-contract tests use fake fetches; they do not establish egress safety.
    monkeypatch.setattr("ingest.youtube_loader._require_youtube_egress", lambda: None)
    # Unit tests call Celery task bodies directly with no request id; do not let
    # the real Redis result backend turn a synthetic invocation into a network test.
    # Patch the Task class method rather than PromiseProxy instances; monkeypatching
    # a Celery PromiseProxy leaks a bound method into task.__dict__ on teardown
    # and shadows later class-level patch("celery.app.task.Task.update_state").
    monkeypatch.setattr("celery.app.task.Task.update_state", Mock())


def test_playlist_task_refuses_worker_flag_mismatch_before_fetch(monkeypatch):
    from ingest import youtube_loader
    from tasks import ingest_tasks

    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", False
    )
    fetch = Mock()
    monkeypatch.setattr(youtube_loader, "get_playlist_video_urls", fetch)

    with pytest.raises(RuntimeError, match="worker canonical timed-caption intake is disabled"):
        ingest_tasks.ingest_playlist.run(
            "https://www.youtube.com/playlist?list=PLFixture",
            tenant_id="scheduled-tenant",
            require_governed=True,
        )

    fetch.assert_not_called()


@pytest.mark.parametrize("tenant_id", [None, "", "  "])
def test_governed_playlist_requires_tenant_before_fetch(monkeypatch, tenant_id):
    from ingest import youtube_loader
    from tasks import ingest_tasks

    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", True
    )
    fetch = Mock()
    monkeypatch.setattr(youtube_loader, "get_playlist_video_urls", fetch)

    with pytest.raises(RuntimeError, match="explicit tenant_id is required"):
        ingest_tasks.ingest_playlist.run(
            "https://www.youtube.com/playlist?list=PLFixture",
            tenant_id=tenant_id,
            require_governed=True,
        )

    fetch.assert_not_called()


def test_child_task_refuses_worker_flag_mismatch_before_container_init(monkeypatch):
    from app import dependencies
    from tasks import ingest_tasks

    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", False
    )
    get_container = Mock(side_effect=AssertionError("must refuse before container init"))
    monkeypatch.setattr(dependencies, "get_container", get_container)

    with pytest.raises(RuntimeError, match="worker canonical timed-caption intake is disabled"):
        ingest_tasks.orchestrate_ingestion.run(
            "https://www.youtube.com/watch?v=fixture123",
            tenant_id="scheduled-tenant",
            require_governed=True,
        )

    get_container.assert_not_called()


def test_playlist_propagates_governed_marker_to_every_child(monkeypatch):
    from unittest.mock import patch

    import celery as celery_module

    from ingest import youtube_loader
    from tasks import ingest_tasks

    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", True
    )
    monkeypatch.setattr(ingest_tasks.settings, "supabase_url", "")
    monkeypatch.setattr(ingest_tasks.settings, "supabase_key", "")
    monkeypatch.setattr(
        youtube_loader,
        "get_playlist_video_urls",
        lambda _url: [{"url": "https://www.youtube.com/watch?v=abcDE123456", "title": "Fixture"}],
    )
    signature = Mock(return_value="child-signature")
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "signature", signature)
    chord = Mock(return_value=lambda _callback: None)
    monkeypatch.setattr(celery_module, "chord", chord)

    with patch("celery.app.task.Task.update_state"):
        result = ingest_tasks.ingest_playlist.run(
            "https://www.youtube.com/playlist?list=PLFixture",
            tenant_id="scheduled-tenant",
            require_governed=True,
        )

    assert result["status"] == "queued"
    assert signature.call_args.kwargs["kwargs"]["tenant_id"] == "scheduled-tenant"
    assert signature.call_args.kwargs["kwargs"]["require_governed"] is True
    assert signature.call_args.kwargs["args"] == ["https://www.youtube.com/watch?v=abcDE123456"]


@pytest.mark.parametrize(
    "urls",
    [
        ["https://www.youtube.com/@channel/videos"],
        ["https://www.youtube.com/watch?v=abcDE123456", "https://example.test/image.jpg"],
        ["https://www.youtube.com/playlist?list=PLNested"],
    ],
)
def test_governed_playlist_rejects_invalid_member_before_any_child_side_effect(monkeypatch, urls):
    from unittest.mock import patch

    import celery as celery_module

    from ingest import youtube_loader
    from tasks import ingest_tasks

    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", True
    )
    monkeypatch.setattr(ingest_tasks.settings, "supabase_url", "https://db.fixture.invalid")
    monkeypatch.setattr(ingest_tasks.settings, "supabase_key", "fixture-key")
    monkeypatch.setattr(
        youtube_loader,
        "get_playlist_video_urls",
        lambda _url: [{"url": url} for url in urls],
    )
    create_db = Mock()
    monkeypatch.setattr("supabase.create_client", create_db)
    chord = Mock()
    monkeypatch.setattr(celery_module, "chord", chord)

    with patch("celery.app.task.Task.update_state"):
        result = ingest_tasks.ingest_playlist.run(
            "https://www.youtube.com/playlist?list=PLFixture",
            tenant_id="scheduled-tenant",
            require_governed=True,
        )

    assert result["status"] == "rejected"
    assert result["processed"] == 0
    create_db.assert_not_called()
    chord.assert_not_called()


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([{"status": "failed", "error": "worker mode mismatch"}], "failed"),
        ([{"status": "success", "result": {"status": "success"}}], "failed"),
        (
            [
                {
                    "status": "success",
                    "result": {"status": "success", "publication_state": "pending_review"},
                },
                {"status": "failed", "error": "worker mode mismatch"},
            ],
            "partial",
        ),
        # Why: a governed rejected child has no pending-review release, so it is a
        # failed member; the batch is "failed" when nothing succeeded.
        ([{"status": "rejected"}], "failed"),
        # Why: a mixed good + rejected batch must never read as success (§26.4.5).
        (
            [
                {
                    "status": "success",
                    "result": {"status": "success", "publication_state": "pending_review"},
                },
                {"status": "rejected", "classification": "policy_rejection"},
            ],
            "partial",
        ),
    ],
)
def test_governed_chord_does_not_report_denied_or_incomplete_children_as_success(
    monkeypatch, results, expected
):
    from tasks import ingest_tasks

    maintenance = Mock()
    monkeypatch.setattr(ingest_tasks.post_ingestion_maintenance, "delay", maintenance)

    result = ingest_tasks.playlist_complete.run(
        results,
        "https://www.youtube.com/playlist?list=PLFixture",
        total_count=len(results),
        require_governed=True,
    )

    assert result["status"] == expected
    maintenance.assert_not_called()


def test_legacy_chord_aggregate_preserves_existing_status_contract(monkeypatch):
    from tasks import ingest_tasks

    maintenance = Mock()
    monkeypatch.setattr(ingest_tasks.post_ingestion_maintenance, "delay", maintenance)

    result = ingest_tasks.playlist_complete.run(
        [
            {"status": "success", "indexing": {"count": 12}},
            {"status": "success", "indexing": {"count": 8}},
            {"status": "rejected"},
        ],
        "https://www.youtube.com/playlist?list=PLFixture",
        total_count=3,
    )

    assert result["status"] == "success"
    assert result["success"] == 2
    assert result["rejected"] == 1
    maintenance.assert_called_once_with(trigger="playlist_complete")


def _governed_child_run(monkeypatch, ingest_result, job_id="job-1"):
    """Run orchestrate_ingestion with a stubbed pipeline result and capture job updates."""
    from unittest.mock import patch

    from tasks import ingest_tasks

    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", True
    )
    container = Mock()
    container.ingestion.ingest_url = Mock(return_value=ingest_result)
    monkeypatch.setattr("app.dependencies.get_container", lambda: container)
    # Why: the pipeline call is stubbed synchronously, so run_async just passes it through.
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "run_async", lambda value: value)
    update = Mock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", update)
    with patch("celery.app.task.Task.update_state"):
        return (
            ingest_tasks.orchestrate_ingestion.run(
                "https://www.youtube.com/watch?v=abcDE123456",
                job_id=job_id,
                tenant_id="scheduled-tenant",
                require_governed=True,
            ),
            update,
            container,
        )


def test_governed_child_returns_structured_rejection_instead_of_raising(monkeypatch):
    # Why: raising turned a deterministic caption rejection into a ChordError that
    # stranded playlist_complete and the parent job.
    result, update, container = _governed_child_run(
        monkeypatch,
        {"status": "rejected", "message": "missing_timed_source_captions", "chunks_indexed": 0},
    )

    assert result["status"] == "rejected"
    assert result["classification"] == "policy_rejection"
    assert result["reason"] == "missing_timed_source_captions"
    assert result["publication_state"] is None
    update.assert_called_with("job-1", "failed", error_message="missing_timed_source_captions")
    # Why: a rejected intake must not touch serving caches (no release exists).
    container.exact_cache.invalidate_all.assert_not_called()


@pytest.mark.parametrize(
    ("bad_result", "expected_status"),
    [
        ({"status": "error", "message": "boom"}, "error"),
        ({"status": "partial", "message": "half registered", "chunks_indexed": 2}, "partial"),
        ({"status": "success"}, "error"),
    ],
)
def test_governed_child_returns_structured_failure_for_non_rejection(
    monkeypatch, bad_result, expected_status
):
    # Why: raising failed the chord (RuntimeError is not retryable), so playlist_complete
    # never ran. A structured failure is counted by playlist_complete instead.
    result, update, container = _governed_child_run(monkeypatch, bad_result)

    assert result["status"] == expected_status
    assert result["publication_state"] is None
    assert result["classification"] == "incomplete_release"
    if bad_result.get("chunks_indexed"):
        # Why: partial members may already be live, so caches must be invalidated.
        container.exact_cache.invalidate_all.assert_called_once()
    else:
        container.exact_cache.invalidate_all.assert_not_called()


def test_governed_child_reports_pipeline_exception_by_type_only(monkeypatch):
    from unittest.mock import patch

    from tasks import ingest_tasks

    class SafeIngestionAbort(Exception):
        pass

    container = Mock()
    container.ingestion.ingest_url = Mock(side_effect=SafeIngestionAbort("secret detail"))
    monkeypatch.setattr("app.dependencies.get_container", lambda: container)
    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", True
    )
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "run_async", lambda value: value)
    monkeypatch.setattr(ingest_tasks, "update_job_progress", Mock())
    with patch("celery.app.task.Task.update_state"):
        result = ingest_tasks.orchestrate_ingestion.run(
            "https://www.youtube.com/watch?v=abcDE123456",
            tenant_id="scheduled-tenant",
            require_governed=True,
        )

    assert result["status"] == "error"
    assert result["reason"] == "SafeIngestionAbort"
    assert "secret detail" not in str(result)


def _governed_child_raising(monkeypatch, exc, retries):
    """Run a governed child whose pipeline raises `exc` at the given Celery retry count."""
    from unittest.mock import patch

    from tasks import ingest_tasks

    container = Mock()
    container.ingestion.ingest_url = Mock(side_effect=exc)
    monkeypatch.setattr("app.dependencies.get_container", lambda: container)
    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", True
    )
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "run_async", lambda value: value)
    monkeypatch.setattr(ingest_tasks, "update_job_progress", Mock())
    task = ingest_tasks.orchestrate_ingestion
    # Why: push_request is how Celery sets request.retries; max_retries is the task attr.
    task.push_request(retries=retries)
    try:
        with patch("celery.app.task.Task.update_state"):
            return task.run(
                "https://www.youtube.com/watch?v=abcDE123456",
                tenant_id="scheduled-tenant",
                require_governed=True,
            )
    finally:
        task.pop_request()


def test_governed_child_retryable_error_still_raises_before_retries_exhausted(monkeypatch):
    # Why: transient faults must keep raising so autoretry can make progress.
    with pytest.raises(ConnectionError):
        _governed_child_raising(monkeypatch, ConnectionError("down"), retries=0)


def test_governed_child_retryable_error_returns_structure_after_retries_exhausted(monkeypatch):
    # Why: re-raising on the final attempt failed the chord, so a scheduled run left no report.
    from tasks import ingest_tasks

    result = _governed_child_raising(
        monkeypatch,
        ConnectionError("secret detail"),
        retries=ingest_tasks.orchestrate_ingestion.max_retries,
    )

    assert result["status"] == "error"
    assert result["classification"] == "ingest_exception"
    assert result["reason"] == "ConnectionError"
    assert "secret detail" not in str(result)


def test_governed_incomplete_release_uses_fixed_reason_not_pipeline_message(monkeypatch):
    # Why: pipeline messages can embed str(e); they must not reach the job row or result.
    result, update, _ = _governed_child_run(
        monkeypatch, {"status": "error", "message": "token=abc123 leaked"}
    )

    assert result["reason"] == "governed intake error"
    assert update.call_args.kwargs["error_message"] == "governed intake error"
    assert "abc123" not in str(result)


def test_ordinary_playlist_with_failed_child_marks_parent_failed(monkeypatch):
    from tasks import ingest_tasks

    update = Mock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", update)
    monkeypatch.setattr(ingest_tasks.post_ingestion_maintenance, "delay", Mock())

    result = ingest_tasks.playlist_complete.run(
        [{"status": "success", "indexing": {"count": 1}}, {"status": "error"}],
        "https://www.youtube.com/playlist?list=PLFixture",
        parent_job_id="job-1",
        total_count=2,
    )

    # Why: the reviewer reproduced "completed" with no error for this input.
    assert result["status"] == "failed"
    assert update.call_args.args[:2] == ("job-1", "failed")
    assert update.call_args.kwargs["error_message"]


def test_ordinary_playlist_all_success_marks_parent_completed(monkeypatch):
    from tasks import ingest_tasks

    update = Mock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", update)
    monkeypatch.setattr(ingest_tasks.post_ingestion_maintenance, "delay", Mock())

    result = ingest_tasks.playlist_complete.run(
        [{"status": "success", "indexing": {"count": 1}}],
        "https://www.youtube.com/playlist?list=PLFixture",
        parent_job_id="job-1",
        total_count=1,
    )

    assert result["status"] == "success"
    assert update.call_args.args[:2] == ("job-1", "completed")
    assert update.call_args.kwargs["error_message"] is None


def test_governed_mixed_batch_updates_parent_job_to_non_success(monkeypatch):
    from tasks import ingest_tasks

    update = Mock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", update)
    monkeypatch.setattr(ingest_tasks.post_ingestion_maintenance, "delay", Mock())

    result = ingest_tasks.playlist_complete.run(
        [
            {
                "status": "success",
                "indexing": {"count": 3},
                "result": {"status": "success", "publication_state": "pending_review"},
            },
            {"status": "rejected", "classification": "policy_rejection"},
        ],
        "https://www.youtube.com/playlist?list=PLFixture",
        parent_job_id="parent-1",
        total_count=2,
        require_governed=True,
    )

    # Why: success 1 / failed 1 is partial; the parent must end in an explicit
    # non-success terminal state carrying the report, never "completed".
    assert (result["status"], result["success"], result["failed"]) == ("partial", 1, 1)
    assert update.call_args.args[:2] == ("parent-1", "failed")
    assert update.call_args.kwargs["error_message"]
