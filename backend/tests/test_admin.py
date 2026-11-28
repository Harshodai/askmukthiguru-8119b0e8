from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app, get_current_user_from_supabase

client = TestClient(app)


def mock_get_current_admin():
    # aal2 required since P1-SEC-1: admin endpoints are MFA-gated.
    return {
        "id": "admin-user-id",
        "email": "admin@example.com",
        "is_superuser": True,
        "aal": "aal2",
    }


@pytest.fixture(autouse=True)
def setup_admin_override():
    # Save original override if any
    original_override = app.dependency_overrides.get(get_current_user_from_supabase)
    # Apply override for this test module
    app.dependency_overrides[get_current_user_from_supabase] = mock_get_current_admin
    yield
    # Restore/cleanup
    if original_override is not None:
        app.dependency_overrides[get_current_user_from_supabase] = original_override
    else:
        app.dependency_overrides.pop(get_current_user_from_supabase, None)


@patch("app.api.admin.get_recent_traces")
def test_fetch_telemetry_traces_success(mock_get_recent):
    mock_get_recent.return_value = [{"id": "trace-1", "user_message": "test"}]
    response = client.get("/api/admin/traces?limit=10")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == "trace-1"
    mock_get_recent.assert_called_once_with(
        10,
        search=None,
        prompt_version_id=None,
        model=None,
        min_judge_score=None,
        from_date=None,
        to_date=None,
    )


@patch("app.api.admin.get_recent_traces")
def test_fetch_telemetry_traces_passes_date_window(mock_get_recent):
    mock_get_recent.return_value = []
    response = client.get(
        "/api/admin/traces?from_date=2026-11-01T00%3A00%3A00Z&to_date=2026-11-29T00%3A00%3A00Z"
    )
    assert response.status_code == 200
    mock_get_recent.assert_called_once_with(
        50,
        search=None,
        prompt_version_id=None,
        model=None,
        min_judge_score=None,
        from_date="2026-11-01T00:00:00Z",
        to_date="2026-11-29T00:00:00Z",
    )


@patch("app.api.admin.get_recent_traces")
def test_fetch_telemetry_traces_returns_503_when_storage_is_unavailable(mock_get_recent):
    import asyncio

    from fastapi import HTTPException

    from app.api.admin import fetch_telemetry_traces
    from app.telemetry_db import TelemetryBackendError

    mock_get_recent.side_effect = TelemetryBackendError("Telemetry storage unavailable")
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(fetch_telemetry_traces(user={}))

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Telemetry storage unavailable"


@patch("app.api.admin.get_query_trace")
def test_fetch_query_trace_success(mock_get_query_trace):
    mock_get_query_trace.return_value = {
        "query": {"id": "trace-1", "user_message": "test"},
        "response": {"id": "resp-1", "response_text": "resp"},
        "retrieval": None,
        "spans": [],
        "triggers": [],
        "safety": [],
    }
    response = client.get("/api/admin/traces/trace-1")
    assert response.status_code == 200
    data = response.json()
    assert data["query"]["id"] == "trace-1"
    mock_get_query_trace.assert_called_once_with("trace-1")


@patch("app.api.admin.get_query_trace")
def test_fetch_query_trace_not_found(mock_get_query_trace):
    mock_get_query_trace.return_value = None
    response = client.get("/api/admin/traces/trace-not-found")
    assert response.status_code == 404


@pytest.mark.asyncio
@patch("app.telemetry_db._get_client")
async def test_get_admins_does_not_require_postgrest_relationship(mock_get_client):
    """Admin listing must survive a schema cache without a user_roles FK relation."""
    from app.telemetry_db import get_admins

    supabase = MagicMock()
    mock_get_client.return_value = supabase
    roles_query = MagicMock()
    roles_query.eq.return_value.limit.return_value.execute.return_value.data = [
        {"user_id": "user-1", "role": "admin", "created_at": "2026-11-28T00:00:00Z"},
        {"user_id": "user-missing", "role": "admin", "created_at": None},
    ]
    users_query = MagicMock()
    users_query.in_.return_value.limit.return_value.execute.return_value.data = [
        {"id": "user-1", "email": "faculty@example.com"}
    ]

    def table(name):
        query = MagicMock()
        if name == "user_roles":
            query.select.return_value = roles_query
        elif name == "auth_users":
            query.select.return_value = users_query
        else:  # pragma: no cover - protects this test from silently querying another table
            raise AssertionError(f"unexpected table: {name}")
        return query

    supabase.table.side_effect = table

    admins = await get_admins()

    assert admins == [
        {
            "id": "user-1",
            "email": "faculty@example.com",
            "role": "admin",
            "created_at": "2026-11-28T00:00:00Z",
        },
        {
            "id": "user-missing",
            "email": "Unknown",
            "role": "admin",
            "created_at": None,
        },
    ]
    assert "auth_users:user_id(email)" not in str(supabase.table.call_args_list)


@patch("app.api.admin.get_eval_runs")
def test_fetch_evaluations_success(mock_get_eval_runs):
    mock_get_eval_runs.return_value = [{"id": "eval-1", "score": 0.98}]
    response = client.get("/api/admin/evaluations")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == "eval-1"
    mock_get_eval_runs.assert_called_once()


@patch("app.telemetry_db._get_client")
def test_fetch_prompts_success(mock_get_client):
    from unittest.mock import MagicMock

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase

    mock_table = MagicMock()
    mock_supabase.table.return_value = mock_table

    mock_select = MagicMock()
    mock_table.select.return_value = mock_select

    mock_execute = MagicMock()
    mock_select.execute.return_value = mock_execute

    mock_execute.data = [{"id": "prompt-1", "name": "System Prompt"}]

    response = client.get("/api/admin/prompts")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == "prompt-1"
    mock_supabase.table.assert_called_once_with("prompt_versions")


@patch("app.telemetry_db._get_client")
def test_fetch_admin_feedback_success(mock_get_client):
    from unittest.mock import MagicMock

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase

    mock_table = MagicMock()
    mock_supabase.table.return_value = mock_table

    mock_select = MagicMock()
    mock_table.select.return_value = mock_select

    mock_order = MagicMock()
    mock_select.order.return_value = mock_order

    mock_limit = MagicMock()
    mock_order.limit.return_value = mock_limit

    mock_execute = MagicMock()
    mock_limit.execute.return_value = mock_execute

    mock_execute.data = [
        {
            "id": "fb-1",
            "user_id": "user-1",
            "rating": 1,
            "query_text": "What is the beautiful state?",
            "answer_text": "A state of calm, joy, connection.",
            "feedback_text": "Helpful",
            "comment": "Helpful",
            "metadata_json": {},
            "created_at": "2026-08-25T00:00:00Z",
        }
    ]

    response = client.get("/api/admin/feedback?limit=50")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == "fb-1"
    assert data[0]["rating"] == 1
    mock_supabase.table.assert_called_once_with("feedback_events")


@patch("app.telemetry_db._get_client")
def test_fetch_admin_feedback_no_client_returns_empty(mock_get_client):
    mock_get_client.return_value = None
    response = client.get("/api/admin/feedback")
    assert response.status_code == 200
    assert response.json() == []


@patch("app.telemetry_db._get_client")
def test_list_staging_queue_success(mock_get_client):
    from unittest.mock import MagicMock

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase
    chain = mock_supabase.table.return_value
    chain.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value.data = [
        {"id": "stg-1", "source_url": "https://example.com/x", "quality_score": 42}
    ]

    response = client.get("/api/admin/staging?status=pending")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == "stg-1"
    mock_supabase.table.assert_called_once_with("staging_quality_queue")


@patch("app.telemetry_db._get_client")
def test_review_staging_item_approve(mock_get_client):
    from unittest.mock import MagicMock

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase
    update_call = mock_supabase.table.return_value.update
    update_call.return_value.eq.return_value.execute.return_value.data = [{"id": "stg-1"}]

    response = client.post(
        "/api/admin/staging/stg-1/review", json={"action": "approve", "notes": "looks fine"}
    )
    assert response.status_code == 200
    assert response.json() == {"status": "success"}
    update_call.assert_called_once()
    payload = update_call.call_args[0][0]
    assert payload["status"] == "approved"
    assert payload["reviewer_notes"] == "looks fine"


@patch("app.telemetry_db._get_client")
def test_review_staging_item_not_found(mock_get_client):
    from unittest.mock import MagicMock

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase
    mock_supabase.table.return_value.update.return_value.eq.return_value.execute.return_value.data = []

    response = client.post("/api/admin/staging/missing/review", json={"action": "reject"})
    assert response.status_code == 404


def test_reject_okf_entry_reads_notes_from_json_body(tmp_path, monkeypatch):
    """Regression: reviewer_notes used to be an unannotated query param, so a
    JSON body (what the frontend actually sends) never reached it and every
    rejection silently recorded reviewer_notes=None.

    Also covers OKF-1 (production audit): the review queue is filesystem-backed
    (staging/) rather than a Supabase table nothing ever populated."""
    import services.memory.okf_store as okf_store

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    entry = staging_dir / "rev-1.md"
    entry.write_text(
        '---\ntype: teaching\ntitle: "Draft Teaching"\nsource: "video-1"\n---\n\nBody text.\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(okf_store, "STAGING_DIR", staging_dir)

    response = client.post(
        "/api/admin/okf/review/rev-1.md/reject", json={"reviewer_notes": "not doctrinal"}
    )
    assert response.status_code == 200
    assert not entry.exists()
    rejected = staging_dir / "_rejected" / "rev-1.md"
    assert rejected.exists()
    assert "not doctrinal" in rejected.read_text(encoding="utf-8")


def test_approve_okf_entry_success_and_traversal_rejection(tmp_path, monkeypatch):
    """Verify approve_okf_entry moves file to OKF_DIR and rejects traversal."""
    import services.memory.okf_store as okf_store

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()

    entry = staging_dir / "rev-2.md"
    entry.write_text(
        '---\ntype: teaching\ntitle: "Approved Teaching"\nsource: "video-2"\n---\n\nApproved body.\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(okf_store, "STAGING_DIR", staging_dir)
    monkeypatch.setattr(okf_store, "OKF_DIR", okf_dir)

    with patch("services.memory.compiler.compile_okf"):
        response = client.post("/api/admin/okf/review/rev-2.md/approve")
    assert response.status_code == 200
    assert not entry.exists()
    assert (okf_dir / "rev-2.md").exists()

    # Invalid filename reject
    response = client.post("/api/admin/okf/review/invalid-ext.txt/approve")
    assert response.status_code == 400


@pytest.mark.asyncio
@patch("app.telemetry_db._get_client")
async def test_get_query_trace_populates_prompt(mock_get_client):
    """OH follow-up: get_query_trace used to hardcode prompt=None even when
    the query row had a prompt_version_id. It must now join prompt_versions."""
    from app.telemetry_db import get_query_trace

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase

    def table_side_effect(name):
        m = MagicMock()
        if name == "chat_queries":
            m.select.return_value.eq.return_value.execute.return_value.data = [
                {"id": "trace-1", "prompt_version_id": "prompt-9"}
            ]
        elif name == "prompt_versions":
            m.select.return_value.eq.return_value.execute.return_value.data = [
                {"id": "prompt-9", "name": "System Prompt", "version": "3"}
            ]
        elif name == "trace_spans":
            m.select.return_value.eq.return_value.order.return_value.execute.return_value.data = []
        else:
            m.select.return_value.eq.return_value.execute.return_value.data = []
        return m

    mock_supabase.table.side_effect = table_side_effect

    trace = await get_query_trace("trace-1")

    assert trace is not None
    assert trace["prompt"] == {"id": "prompt-9", "name": "System Prompt", "version": "3"}
    # feedback stays None — feedback_events.query_id is never populated
    # (see the comment in telemetry_db.get_query_trace).
    assert trace["feedback"] is None


@pytest.mark.asyncio
@patch("app.telemetry_db._get_client")
async def test_get_query_trace_no_prompt_version_id(mock_get_client):
    """Old traces predating prompt versioning have no prompt_version_id —
    prompt must stay None and prompt_versions must not even be queried."""
    from app.telemetry_db import get_query_trace

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase

    def table_side_effect(name):
        m = MagicMock()
        if name == "chat_queries":
            m.select.return_value.eq.return_value.execute.return_value.data = [
                {"id": "trace-2", "prompt_version_id": None}
            ]
        elif name == "trace_spans":
            m.select.return_value.eq.return_value.order.return_value.execute.return_value.data = []
        else:
            m.select.return_value.eq.return_value.execute.return_value.data = []
        return m

    mock_supabase.table.side_effect = table_side_effect

    trace = await get_query_trace("trace-2")

    assert trace is not None
    assert trace["prompt"] is None
    called_tables = {c.args[0] for c in mock_supabase.table.call_args_list}
    assert "prompt_versions" not in called_tables


@patch("services.memory.okf_store.OKFStore.list_entries")
@patch("app.telemetry_db._get_client")
def test_list_okf_entries_attaches_verified_for_approved_review_match(
    mock_get_client, mock_list_entries
):
    """A live entry whose title matches an approved okf_review_queue row should
    surface verified={by, at}; a live entry with no matching approval row
    should not — regression for the OkfManager VerifiedBadge always showing
    'unverified' because list_okf_entries never returned a verified field."""
    from services.memory.okf_store import OKFEntry

    mock_list_entries.return_value = [
        OKFEntry(
            path=Path("memory/okf/shared/beautiful-state.md"),
            meta={"title": "Beautiful State", "type": "teaching", "source": "video-1"},
            body="A state of calm, joy, connection.",
        ),
        OKFEntry(
            path=Path("memory/okf/shared/unreviewed.md"),
            meta={"title": "Unreviewed Teaching", "type": "teaching", "source": "video-2"},
            body="Some other teaching.",
        ),
    ]

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase
    mock_supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
        {
            "entry_json": {"title": "Beautiful State"},
            "reviewed_by": "admin-user-id",
            "reviewed_at": "2026-08-01T00:00:00Z",
        }
    ]

    response = client.get("/api/admin/okf")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2

    by_title = {e["title"]: e for e in data["entries"]}
    assert by_title["Beautiful State"]["verified"] == {
        "by": "human:admin-user-id",
        "at": "2026-08-01T00:00:00Z",
    }
    assert by_title["Unreviewed Teaching"]["verified"] is None
    mock_supabase.table.assert_called_once_with("okf_review_queue")


@patch("services.memory.okf_store.OKFStore.list_entries")
@patch("app.telemetry_db._get_client")
def test_list_okf_entries_degrades_when_supabase_unavailable(mock_get_client, mock_list_entries):
    """No Supabase client (or a failing query) must not crash the endpoint —
    verified just stays unset, matching what VerifiedBadge already renders."""
    from services.memory.okf_store import OKFEntry

    mock_list_entries.return_value = [
        OKFEntry(
            path=Path("memory/okf/shared/beautiful-state.md"),
            meta={"title": "Beautiful State", "type": "teaching", "source": "video-1"},
            body="A state of calm, joy, connection.",
        ),
    ]
    mock_get_client.return_value = None

    response = client.get("/api/admin/okf")
    assert response.status_code == 200
    data = response.json()
    assert data["entries"][0]["verified"] is None


@pytest.mark.asyncio
@patch("app.telemetry_db._get_client")
async def test_get_topic_clusters_groups_by_keyword_and_averages_faithfulness(mock_get_client):
    """TopicsPage.tsx used to always render empty — get_topic_clusters() was
    an explicit placeholder always returning []. Regression: it must now
    group real queries by their most distinctive keyword and average
    faithfulness per group, matching the QueryCluster shape the frontend
    (and mockData.ts's dev fallback) already expects."""
    from app.telemetry_db import get_topic_clusters

    mock_supabase = MagicMock()
    mock_get_client.return_value = mock_supabase
    mock_supabase.table.return_value.select.return_value.order.return_value.limit.return_value.execute.return_value.data = [
        {
            "id": "q1",
            "query_text": "What is the beautiful state?",
            "chat_responses": [{"faithfulness": 0.9}],
        },
        {
            "id": "q2",
            "query_text": "How do I return to the beautiful state after conflict?",
            "chat_responses": [{"faithfulness": 0.7}],
        },
        {
            "id": "q3",
            "query_text": "What is Serene Mind?",
            "chat_responses": [{"faithfulness": 0.8}],
        },
    ]

    clusters = await get_topic_clusters()

    by_label = {c["cluster_label"]: c for c in clusters}
    assert "Beautiful" in by_label
    assert by_label["Beautiful"]["size"] == 2
    assert by_label["Beautiful"]["avg_faithfulness"] == pytest.approx(0.8)
    assert "Serene" in by_label
    assert by_label["Serene"]["size"] == 1


@patch("app.telemetry_db._get_client")
def test_topic_clusters_route_returns_empty_without_supabase(mock_get_client):
    mock_get_client.return_value = None
    response = client.get("/api/admin/topic-clusters")
    assert response.status_code == 200
    assert response.json() == []


def test_okf_safe_staging_filename_security():
    """Verify _safe_staging_filename strictly blocks traversal and non-md extensions."""
    from fastapi import HTTPException

    from app.api.admin import _safe_staging_filename

    # Valid filenames
    assert _safe_staging_filename("rev-1.md") == "rev-1.md"
    assert _safe_staging_filename("valid_name-123.md") == "valid_name-123.md"
    # Names the review-queue listing can return must stay actionable.
    assert _safe_staging_filename("v1.2_x.md") == "v1.2_x.md"
    assert _safe_staging_filename("hand staged.md") == "hand staged.md"

    # Traversal and invalid patterns
    for invalid in [
        "../rev-1.md",
        "../../etc/passwd",
        "rev-1.txt",
        "rev-1",
        "dir/rev-1.md",
        "rev;rm.md",
        "rev$1.md",
        ".md",
        "..md",
        "a..b.md",
        "",
    ]:
        with pytest.raises(HTTPException) as exc_info:
            _safe_staging_filename(invalid)
        assert exc_info.value.status_code == 400


def test_vector_optimizer_health_check_masks_exceptions():
    """Verify get_index_health does not leak raw exception strings."""
    from services.vector_optimizer import VectorIndexOptimizer

    mock_service = MagicMock()
    mock_service._collection = "test_col"
    mock_service._client.get_collection.side_effect = RuntimeError(
        "Sensitive db credentials or internal traceback"
    )

    optimizer = VectorIndexOptimizer(mock_service)
    health = optimizer.get_index_health()

    assert health["status"] == "unknown"
    assert health["error"] == "Collection health check unavailable"
    assert "Sensitive" not in health["error"]
