"""Row 26.1.7 item 3: takedown DB mark + read-time fences for saved answers/notebooks."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from app.api import feedback
from services import notebook_service as ns
from services.corpus_takedown import CorpusTakedownEngine

CITES = [{"video_id": "v1", "verbatim_text": "quote"}]


def _patch_guard(monkeypatch, result):
    async def fake(citations, verbatim=False):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("services.chat_evidence.citations_current", fake)


@pytest.mark.parametrize("verdict", [False, RuntimeError("down")])
def test_saved_answer_withdrawn_or_guard_error_blanks_quote(monkeypatch, verdict):
    _patch_guard(monkeypatch, verdict)
    out = asyncio.run(feedback._fence_saved_answer({"answer_text": "q", "citations": CITES}))
    assert out["withdrawn"] is True and out["answer_text"] == "" and out["citations"] == []


def test_saved_answer_current_untouched(monkeypatch):
    _patch_guard(monkeypatch, True)
    rec = {"answer_text": "q", "citations": CITES}
    assert asyncio.run(feedback._fence_saved_answer(rec)) == rec


@pytest.mark.parametrize("verdict", [False, RuntimeError("down")])
def test_notebook_item_withdrawn_or_guard_error_blanks_quote(monkeypatch, verdict):
    _patch_guard(monkeypatch, verdict)
    out = asyncio.run(ns._fence_item({"id": "i", "answer": "a", "citations": CITES}))
    assert out["withdrawn"] is True and out["answer"] == "" and out["citations"] == []


def test_notebook_item_current_untouched(monkeypatch):
    _patch_guard(monkeypatch, True)
    item = {"id": "i", "answer": "a", "citations": CITES}
    assert asyncio.run(ns._fence_item(item)) == item


def _engine(tmp_path):
    return CorpusTakedownEngine(audit_log_path=tmp_path / "a.jsonl")


def test_mark_db_withdrawn_updates_message_citations(tmp_path):
    sb = MagicMock()
    sb.table.return_value.select.return_value.in_.return_value.execute.return_value.data = [
        {"id": "r1"}
    ]
    out = _engine(tmp_path)._mark_db_withdrawn(sb, "v1")
    assert out == {"count": 1, "tables": ["message_citations"]}
    sb.table.return_value.update.assert_called_once_with({"withdrawn_by_source": True})


def test_mark_db_withdrawn_error_propagates(tmp_path):
    sb = MagicMock()
    sb.table.return_value.select.side_effect = RuntimeError("db down")
    with pytest.raises(RuntimeError):
        _engine(tmp_path)._mark_db_withdrawn(sb, "v1")


def test_takedown_surfaces_db_failure(tmp_path):
    eng = _engine(tmp_path)
    eng._get_qdrant = lambda: None
    eng._get_redis = lambda: None
    sb = MagicMock()
    sb.table.side_effect = RuntimeError("db down")
    eng._get_supabase = lambda: sb
    report = eng.takedown("v1", "legal", dry_run=False)
    assert report["success"] is False and report["database"]["error"] == "RuntimeError"
