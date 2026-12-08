"""Partial ingestion must not become a completed job (GOAL_ACCEPTANCE_AUDIT §26.4.5).

Stubs: the container, ingest_book and telemetry are in-process fakes; the REAL code under
test is the status handling in tasks.ingest_tasks. The coroutine is closed unawaited by
run_async stubs only where it is a MagicMock, so nothing touches Qdrant (patched at use).
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from tasks import ingest_tasks


def _states(update: MagicMock) -> list[str]:
    return [c.args[1] for c in update.call_args_list]


@pytest.fixture
def update(monkeypatch):
    m = MagicMock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", m)
    return m


def _run_book(monkeypatch, result):
    import ingest.book_ingest as book

    async def fake_ingest_book(path, collection):
        return result

    monkeypatch.setattr(book, "ingest_book", fake_ingest_book)
    # Why: run the real coroutine on the worker loop path, but the stub never touches Qdrant.
    monkeypatch.setattr(
        ingest_tasks.AsyncTask, "run_async", lambda self, coro: __import__("asyncio").run(coro)
    )
    return ingest_tasks.ingest_book_task.run("book.json", "col", job_id="j1")


def test_partial_book_marks_job_failed_with_report(monkeypatch, update):
    result = {
        "status": "partial",
        "chunks_indexed": 3,
        "chunks_dropped": 2,
        "lightrag_chunks_failed": 0,
    }
    out = _run_book(monkeypatch, result)
    assert out["status"] == "partial"
    assert _states(update) == ["running", "failed"]
    assert "chunks_dropped=2" in update.call_args.kwargs["error_message"]


def test_successful_book_marks_job_completed(monkeypatch, update):
    _run_book(monkeypatch, {"status": "success", "chunks_indexed": 5})
    assert _states(update) == ["running", "completed"]


def _run_document(monkeypatch, ingest_result):
    container = MagicMock()

    async def fake_ingest_raw_text(**kwargs):
        return ingest_result

    container.ingestion.ingest_raw_text = fake_ingest_raw_text
    from app import dependencies

    monkeypatch.setattr(dependencies, "get_container", lambda: container)

    def run_async(self, coro):
        # Why: the telemetry coroutine (log_ingestion_run) must not reach real stores.
        if getattr(coro, "__qualname__", "").startswith("log_ingestion_run"):
            coro.close()
            return None
        return __import__("asyncio").run(coro)

    monkeypatch.setattr(ingest_tasks.AsyncTask, "run_async", run_async)
    out = ingest_tasks.ingest_document_task.run("txt", "https://x/doc", "T", job_id="j2")
    return out, container


@pytest.mark.parametrize("status", ["partial", "rejected"])
def test_partial_document_marks_job_failed_and_invalidates_caches(monkeypatch, update, status):
    out, container = _run_document(
        monkeypatch, {"status": status, "chunks_indexed": 1, "message": "dropped 2 chunks"}
    )
    assert out["status"] == status
    assert _states(update) == ["running", "failed"]
    assert update.call_args.kwargs["error_message"] == "dropped 2 chunks"
    # Why: chunks_indexed=1 means members are already live, so stale answers must go.
    container.exact_cache.invalidate_all.assert_called_once()


def test_successful_document_marks_job_completed(monkeypatch, update):
    out, _ = _run_document(monkeypatch, {"status": "success", "chunks_indexed": 4})
    assert out["status"] == "success"
    assert _states(update) == ["running", "completed"]
