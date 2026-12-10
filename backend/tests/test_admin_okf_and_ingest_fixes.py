"""Targeted regression tests for Workstream 3.3 / 4 backend admin, OKF, and ingestion fixes."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app, get_current_user_from_supabase

client = TestClient(app)


@pytest.fixture
def admin_user():
    user = {"id": "admin-1", "email": "admin@example.com", "is_superuser": True, "aal": "aal2"}
    app.dependency_overrides[get_current_user_from_supabase] = lambda: user
    yield user
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _reset_admin_rate_limiter():
    from app.main import _ADMIN_RATE_LIMITER

    def _clear():
        for lim in (_ADMIN_RATE_LIMITER, getattr(_ADMIN_RATE_LIMITER, "_fallback", None)):
            if lim is None:
                continue
            for attr in ("_requests", "_buckets", "_fallback_requests"):
                store = getattr(lim, attr, None)
                if isinstance(store, dict):
                    store.clear()

    _clear()
    yield
    _clear()


def _chainable_table(rows_by_call: list | None = None, single_data=None):
    tbl = MagicMock()
    for method in (
        "select",
        "eq",
        "neq",
        "order",
        "limit",
        "gte",
        "in_",
        "insert",
        "update",
        "upsert",
        "delete",
    ):
        getattr(tbl, method).return_value = tbl
    if rows_by_call is not None:
        tbl.execute.side_effect = [SimpleNamespace(data=r) for r in rows_by_call]
    else:
        tbl.execute.return_value = SimpleNamespace(
            data=single_data if single_data is not None else []
        )
    return tbl


# ---------------------------------------------------------------------------
# 1. OKF Triage Staging YAML Frontmatter & Review Audit Queue
# ---------------------------------------------------------------------------


def test_triage_staging_parses_yaml_frontmatter(admin_user, tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "_rejected").mkdir()
    (staging / "_rejected" / "ignored.md").write_text(
        "---\ntitle: Ignored\n---\nNo\n", encoding="utf-8"
    )
    (staging / "README.md").write_text("---\ntitle: Readme\n---\nReserved\n", encoding="utf-8")
    (staging / "note_one.md").write_text(
        "---\n"
        "title: Inner Witness\n"
        "description: Witnessing thoughts calmly\n"
        "source: https://youtube.com/watch?v=abc\n"
        "teacher: Sri Bhagavan\n"
        "---\n\n"
        "Observe the thought without fighting it.\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("services.memory.okf_store.STAGING_DIR", staging)
    captured_entries: list[dict] = []

    def _fake_score(entry: dict) -> float:
        captured_entries.append(entry)
        return 0.85

    with patch("services.memory.compiler.score_staged_entry", side_effect=_fake_score):
        resp = client.post("/api/admin/okf/triage-staging")

    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["counts"] == {"high": 1, "medium": 0, "low": 0}
    item = body["entries"]["high"][0]
    assert item["title"] == "Inner Witness"
    assert item["description"] == "Witnessing thoughts calmly"
    assert item["source"] == "https://youtube.com/watch?v=abc"
    assert item["teacher"] == "Sri Bhagavan"
    assert captured_entries[0]["title"] == "Inner Witness"
    assert captured_entries[0]["body"] == "Observe the thought without fighting it."


def test_okf_review_includes_metadata_and_approve_reject_write_audit(
    admin_user, tmp_path, monkeypatch
):
    staging = tmp_path / "staging"
    okf_dir = tmp_path / "okf"
    staging.mkdir()
    okf_dir.mkdir()

    (staging / "entry_approve.md").write_text(
        "---\n"
        "title: Deeksha Grace\n"
        "description: Grace overview\n"
        "source_video_id: vid-111\n"
        "source_video_title: Morning Satsang\n"
        "guru_slug: sri-bhagavan\n"
        "---\n\n"
        "Grace operates effortlessly.\n",
        encoding="utf-8",
    )
    (staging / "entry_reject.md").write_text(
        "---\n"
        "title: Unclear Clip\n"
        "source_video_id: vid-222\n"
        "source_video_title: Evening Q&A\n"
        "guru_slug: sri-amma\n"
        "---\n\n"
        "Too brief.\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("services.memory.okf_store.STAGING_DIR", staging)
    monkeypatch.setattr("services.memory.okf_store.OKF_DIR", okf_dir)
    # The lifecycle lock belongs beside the compiled index; keep this test's
    # lock file inside its disposable directory rather than the checkout.
    monkeypatch.setattr("services.memory.compiler._COMPILED_PATH", tmp_path / "compiled.json")

    list_resp = client.get("/api/admin/okf/review")
    assert list_resp.status_code == 200
    items = {item["id"]: item for item in list_resp.json()}
    assert items["entry_approve.md"]["source_video_title"] == "Morning Satsang"
    assert items["entry_approve.md"]["guru_slug"] == "sri-bhagavan"

    audit_table = _chainable_table(single_data=[])
    audit_table.execute.side_effect = lambda: SimpleNamespace(data=[])
    mock_client = MagicMock()
    mock_client.table.return_value = audit_table

    with (
        patch("app.telemetry_db._get_client", return_value=mock_client),
        patch(
            "services.memory.compiler.compile_okf", return_value=tmp_path / "compiled.json"
        ) as mock_compile,
    ):
        approve_resp = client.post("/api/admin/okf/review/entry_approve.md/approve")
        reject_resp = client.post(
            "/api/admin/okf/review/entry_reject.md/reject",
            json={"reviewer_notes": "Needs fuller context"},
        )

    assert approve_resp.status_code == 200
    assert approve_resp.json()["lifecycle_state"] == "approved"
    assert not mock_compile.called
    assert (okf_dir / "entry_approve.md").exists()
    assert reject_resp.status_code == 200
    assert (staging / "_rejected" / "entry_reject.md").exists()

    insert_calls = [call.args[0] for call in audit_table.insert.call_args_list]
    assert len(insert_calls) == 2
    assert insert_calls[0]["status"] == "approved"
    assert insert_calls[0]["source_video_title"] == "Morning Satsang"
    assert insert_calls[0]["guru_slug"] == "sri-bhagavan"
    assert insert_calls[1]["status"] == "rejected"
    assert insert_calls[1]["reviewer_notes"] == "Needs fuller context"
    assert insert_calls[1]["guru_slug"] == "sri-amma"


def test_okf_compile_dispatches_celery_and_falls_back_to_sync(admin_user, tmp_path, monkeypatch):
    mock_task = MagicMock()
    mock_task.id = "celery-okf-42"

    with (
        patch("tasks.okf_compile_tasks.compile_okf_index.delay", return_value=mock_task),
        patch("app.api.admin.celery_app") as mock_celery,
    ):
        mock_celery.conf.task_always_eager = False
        resp = client.post("/api/admin/okf/compile")

    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "task_id": "celery-okf-42",
        "status": "queued",
        "mode": "celery",
    }

    compiled_path = tmp_path / "compiled.json"
    with (
        patch(
            "tasks.okf_compile_tasks.compile_okf_index.delay", side_effect=OSError("broker down")
        ),
        patch("services.memory.compiler.compile_okf", return_value=compiled_path),
        patch("app.api.admin.celery_app") as mock_celery,
    ):
        mock_celery.conf.task_always_eager = False
        fallback_resp = client.post("/api/admin/okf/compile")

    assert fallback_resp.status_code == 200
    assert fallback_resp.json()["mode"] == "sync"
    assert fallback_resp.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# 2. Governed OKF Reviews & Outbox Drain
# ---------------------------------------------------------------------------


def test_governed_okf_reviews_crud_decision_and_drain(admin_user):
    reviews_tbl = _chainable_table(
        single_data=[
            {
                "review_id": "rev-1",
                "revision_id": 2,
                "evidence_id": "ev-1",
                "tenant_id": "oneness",
                "title": "Awareness",
                "body": "Stay as the observer.",
                "concepts": ["awareness"],
                "reviewer_id": "admin-1",
                "review_ref": "PR-130",
                "review_status": "approved",
                "reviewed_at": datetime.now(UTC).isoformat(),
            }
        ]
    )
    proj_tbl = _chainable_table(
        single_data=[{"review_id": "rev-1", "revision_id": 2, "evidence_id": "ev-1"}]
    )
    outbox_tbl = _chainable_table(
        single_data=[
            {
                "outbox_id": "ob-1",
                "target_store": "okf",
                "status": "delivered",
                "attempts": 1,
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
    )
    mock_client = MagicMock()

    def _table(name: str):
        return {
            "evidence_okf_reviews": reviews_tbl,
            "evidence_okf_projection": proj_tbl,
            "corpus_sync_outbox": outbox_tbl,
        }[name]

    mock_client.table.side_effect = _table

    with patch("app.telemetry_db._get_client", return_value=mock_client):
        get_resp = client.get("/api/admin/okf/governed-reviews")
        assert get_resp.status_code == 200
        payload = get_resp.json()
        assert payload["summary"] == {"total_reviews": 1, "projected": 1, "pending_outbox": 0}
        assert payload["reviews"][0]["projected"] is True
        assert payload["reviews"][0]["projection_in_sync"] is True

        create_resp = client.post(
            "/api/admin/okf/governed-reviews",
            json={
                "evidence_id": "ev-2",
                "title": "Surrender",
                "body": "Let go of resistance.",
                "concepts": ["surrender"],
                "review_ref": "DOC-2",
                "review_status": "approved",
            },
        )
        assert create_resp.status_code == 200
        assert create_resp.json()["ok"] is True

        decide_resp = client.post(
            "/api/admin/okf/governed-reviews/rev-1/decision",
            json={"decision": "rejected", "review_ref": "DOC-3"},
        )
        assert decide_resp.status_code == 200
        assert decide_resp.json()["ok"] is True

        fake_store = MagicMock()
        fake_store.dispatch_one.side_effect = [True, False]
        with (
            patch("services.evidence_governance.EvidenceGovernanceStore", return_value=fake_store),
            patch("services.evidence_adapters.okf_projection.GovernedOKFProjection"),
            patch("services.embedding_service.get_embedding_service"),
        ):
            drain_resp = client.post("/api/admin/okf/outbox/drain?sync=true")

        assert drain_resp.status_code == 200
        assert drain_resp.json() == {
            "ok": True,
            "status": "ok",
            "delivered": 1,
            "mode": "sync",
            "counts": {"okf": 1},
        }


# ---------------------------------------------------------------------------
# 3. Ingest Jobs, Annotations, Cost Budget Ledger, Blank-ID Upserts, Settings
# ---------------------------------------------------------------------------


def test_ingest_jobs_and_ingest_url_route_paths(admin_user):
    jobs_tbl = _chainable_table(
        single_data=[{"id": "job-1", "status": "queued", "source_url": "https://a.org"}]
    )
    mock_client = MagicMock()
    mock_client.table.return_value = jobs_tbl

    with (
        patch("app.telemetry_db._get_client", return_value=mock_client),
        patch("app.telemetry_db.list_ingest_jobs", create=True, side_effect=None) as _,
    ):
        # Simulate direct DB fallback when helper isn't defined by deleting attribute if any
        if hasattr(
            __import__("app.telemetry_db", fromlist=["list_ingest_jobs"]), "list_ingest_jobs"
        ):
            resp = client.get("/api/admin/ingest-jobs")
            assert resp.status_code == 200
        else:
            resp = client.get("/api/admin/ingest-jobs")
            assert resp.status_code == 200
            assert resp.json()[0]["id"] == "job-1"

    mock_task = MagicMock(id="web-task-1")
    mock_task.delay.return_value = mock_task
    with (
        patch(
            "ingestion.web_ingest_pipeline._validate_and_normalize",
            new=AsyncMock(return_value="https://example.com/guide"),
        ),
        patch("ingestion.web_ingest_pipeline._require_isolated_egress"),
        # OPEN-ENG-37 dispatch gate: stub the worker-liveness check (kept real in test_untrusted_ingest_role).
        patch("ingest.youtube_loader._require_untrusted_ingest_worker"),
        patch("tasks.web_ingest_tasks.ingest_url_task", mock_task),
    ):
        url_resp = client.post("/api/admin/ingest-url", json={"url": "https://example.com/guide"})
        assert url_resp.status_code == 200
        assert url_resp.json()["task_id"] == "web-task-1"


def test_create_annotation_and_blank_id_upserts_and_settings(admin_user):
    chat_tbl = _chainable_table(single_data=[{"id": "resp-99"}])
    ann_tbl = _chainable_table(
        single_data=[{"id": "ann-1", "response_id": "resp-99", "label": "good", "notes": "Clear"}]
    )
    rules_tbl = _chainable_table(single_data=[{"id": "rule-uuid-1"}])
    gq_tbl = _chainable_table(single_data=[{"id": "gq-uuid-1"}])
    settings_tbl = _chainable_table(
        rows_by_call=[
            [
                {
                    "value": {
                        "web_search_allowed_domains": ["oneness.org"],
                        "telemetry_retention_days": 30,
                        "redact_pii": True,
                    }
                }
            ],
            [
                {
                    "value": {
                        "web_search_allowed_domains": ["oneness.org"],
                        "telemetry_retention_days": 45,
                        "redact_pii": False,
                    }
                }
            ],
        ]
    )

    mock_client = MagicMock()

    def _table(name: str):
        return {
            "chat_responses": chat_tbl,
            "annotations": ann_tbl,
            "alert_rules": rules_tbl,
            "golden_questions": gq_tbl,
            "app_settings": settings_tbl,
        }[name]

    mock_client.table.side_effect = _table

    with patch("app.telemetry_db._get_client", return_value=mock_client):
        ann_resp = client.post(
            "/api/admin/annotations",
            json={
                "query_id": "q-123",
                "label": "good",
                "notes": "Clear",
                "promoted_to_golden": True,
            },
        )
        assert ann_resp.status_code == 200
        assert ann_resp.json()["annotation"]["response_id"] == "resp-99"

        rule_resp = client.post(
            "/api/admin/alert-rules",
            json={
                "name": "Latency Alert",
                "metric": "p95_latency_ms",
                "comparator": ">",
                "threshold": 2500,
            },
        )
        assert rule_resp.status_code == 200
        assert rule_resp.json()["id"] == "rule-uuid-1"
        rules_tbl.insert.assert_called_once()

        gq_resp = client.post(
            "/api/admin/golden-questions",
            json={"question": "What is awareness?", "expected_concepts": ["awareness"]},
        )
        assert gq_resp.status_code == 200
        assert gq_resp.json()["id"] == "gq-uuid-1"
        gq_tbl.insert.assert_called_once()

        set_resp = client.post(
            "/api/admin/settings",
            json={"telemetry_retention_days": 45, "redact_pii": False},
        )
        assert set_resp.status_code == 200
        assert set_resp.json()["telemetry_retention_days"] == 45
        assert set_resp.json()["redact_pii"] is False


def test_cost_breakdown_includes_tokens_and_openrouter_budget(admin_user):
    from app.dependencies import get_container_async

    fake_report = SimpleNamespace(
        total_cost_usd=1.25,
        total_calls=12,
        total_tokens_in=15000,
        total_tokens_out=5000,
        by_model={
            "openai/gpt-4o-mini": {
                "tokens_in": 15000,
                "tokens_out": 5000,
                "cost_usd": 1.25,
                "calls": 12,
            }
        },
        by_provider={"openrouter": 1.25},
        unique_users=3,
        unique_sessions=5,
    )
    fake_ledger = (2.5, 14.0)
    budget_settings = SimpleNamespace(
        openrouter_budget_guard_enabled=True,
        openrouter_daily_budget_usd=10.0,
        openrouter_monthly_budget_usd=100.0,
    )
    with (
        patch("app.api.admin.read_spend_ledger", return_value=fake_ledger),
        patch("app.api.admin.settings", budget_settings),
    ):
        mock_tracker = MagicMock()
        mock_tracker.get_usage_report.return_value = fake_report
        app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
            cost_tracker=mock_tracker
        )
        try:
            resp = client.get("/api/admin/cost-breakdown")
        finally:
            app.dependency_overrides.pop(get_container_async, None)

    assert resp.status_code == 200
    data = resp.json()
    assert data["total_tokens_in"] == 15000
    assert data["total_tokens_out"] == 5000
    assert data["total_tokens"] == 20000
    assert data["daily_remaining_usd"] == pytest.approx(7.5)
    assert data["monthly_remaining_usd"] == pytest.approx(86.0)
    assert data["budget_remaining_usd"] == pytest.approx(7.5)


# ---------------------------------------------------------------------------
# 4. Ingestion Tasks & Pipelines Call telemetry_db.log_ingestion_run
# ---------------------------------------------------------------------------


def test_ingest_pipelines_and_tasks_log_ingestion_run(tmp_path):
    from tasks.ingest_tasks import ingest_document_task
    from tasks.okf_compile_tasks import compile_okf_index
    from tasks.okf_extract_tasks import extract_okf_entries
    from tasks.web_ingest_tasks import ingest_url_task

    mock_container = MagicMock()
    mock_container.ingestion.ingest_raw_text = AsyncMock(
        return_value={"status": "success", "chunks_indexed": 4}
    )

    with (
        patch("app.telemetry_db.log_ingestion_run", new=AsyncMock()) as mock_log,
        patch("app.dependencies.get_container", return_value=mock_container),
        patch("tasks.ingest_tasks.update_job_progress", return_value=None),
    ):
        res = ingest_document_task(
            "Teachings sample content",
            source_url="https://doc.example",
            title="Doc Title",
            job_id="j-doc",
        )
        assert res["status"] == "success"
        mock_log.assert_called_once()
        payload = mock_log.call_args.args[0]
        assert payload["source"] == "https://doc.example"
        assert payload["status"] == "ok"
        assert payload["chunks_added"] == 4

    with (
        patch("app.telemetry_db.log_ingestion_run", new=AsyncMock()) as mock_log,
        patch(
            "ingestion.web_ingest_pipeline.ingest_url",
            new=AsyncMock(return_value=[{"text": "c1"}, {"text": "c2"}, {"text": "c3"}]),
        ),
        patch("tasks.web_ingest_tasks._index_chunks", return_value=None),
    ):
        res = ingest_url_task("https://web.example/path", mode="auto")
        assert res["status"] == "ok"
        mock_log.assert_called_once()
        payload = mock_log.call_args.args[0]
        assert payload["source"] == "https://web.example/path"
        assert payload["status"] == "ok"
        assert payload["chunks_added"] == 3

    compiled_file = tmp_path / "compiled.json"
    compiled_file.write_text('{"entries": [{"id": "1"}, {"id": "2"}]}', encoding="utf-8")
    with (
        patch("app.telemetry_db.log_ingestion_run", new=AsyncMock()) as mock_log,
        patch("tasks.okf_compile_tasks.compile_okf", return_value=compiled_file),
    ):
        res = compile_okf_index()
        assert res["status"] == "ok"
        mock_log.assert_called_once()
        payload = mock_log.call_args.args[0]
        assert payload["source"] == "okf:compile"
        assert payload["status"] == "ok"
        assert payload["chunks_added"] == 2

    with (
        patch("app.telemetry_db.log_ingestion_run", new=AsyncMock()) as mock_log,
        patch(
            "scripts.extract_okf_from_stores.extract_okf",
            new=AsyncMock(return_value=[tmp_path / "a.md", tmp_path / "b.md"]),
        ),
    ):
        res = extract_okf_entries(target_topic="silence", limit=5)
        assert res["entries_written"] == 2
        mock_log.assert_called_once()
        payload = mock_log.call_args.args[0]
        assert payload["source"] == "okf:extract:silence"
        assert payload["chunks_added"] == 2
        assert payload["status"] == "ok"
