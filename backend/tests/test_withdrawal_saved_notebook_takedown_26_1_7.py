"""Row 26.1.7 item 3: takedown DB mark + read-time fences for saved answers/notebooks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from qdrant_client.http import models as qmodels

from app.api import feedback
from app.config import settings
from services import notebook_service as ns
from services.corpus_takedown import CorpusTakedownEngine
from services.tenant_context import TenantScopeError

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
    select_q = MagicMock()
    in_q = MagicMock()
    order_q = MagicMock()
    range_q = MagicMock()
    range_q.execute.return_value = SimpleNamespace(data=[{"id": "r1"}])
    order_q.range.return_value = range_q
    in_q.order.return_value = order_q
    in_q.execute.return_value = SimpleNamespace(data=[{"id": "r1", "withdrawn_by_source": True}])
    select_q.in_.return_value = in_q
    sb.table.return_value.select.return_value = select_q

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


def test_takedown_validates_inputs_and_governed_scope(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    with pytest.raises(ValueError, match="source_identity"):
        eng.takedown("   ", "legal")
    with pytest.raises(ValueError, match="reason"):
        eng.takedown("v1", "  ")
    with pytest.raises(TenantScopeError, match="Ambiguous scope"):
        eng.takedown("v1", "legal", tenant_id="t1")
    with pytest.raises(TenantScopeError, match="Ambiguous scope"):
        eng.takedown("v1", "legal", corpus_id="c1")
    with pytest.raises(TenantScopeError, match="requires explicit"):
        eng.takedown("v1", "legal", require_explicit_scope=True)

    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_test")
    with pytest.raises(TenantScopeError, match="requires explicit"):
        eng.takedown("v1", "legal")


def _healthy_supabase_mock():
    sb = MagicMock()
    select_q = MagicMock()
    in_q = MagicMock()
    order_q = MagicMock()
    range_q = MagicMock()
    range_q.execute.return_value = SimpleNamespace(data=[])
    order_q.range.return_value = range_q
    in_q.order.return_value = order_q
    select_q.in_.return_value = in_q
    sb.table.return_value.select.return_value = select_q
    return sb


def _healthy_redis_mock():
    r = MagicMock()
    r.scan.return_value = (0, [])
    return r


def _healthy_qdrant_mock(point_ids=()):
    q = MagicMock()
    q.get_aliases.return_value = qmodels.CollectionsAliasesResponse(
        aliases=[qmodels.AliasDescription(alias_name="first_person", collection_name="fp_col")]
    )
    col = MagicMock()
    col.name = "fp_col"
    q.get_collections.return_value = SimpleNamespace(collections=[col])
    pts = [
        SimpleNamespace(
            id=pid, payload={"quality_status": "quarantined", "rights_status": "revoked"}
        )
        for pid in point_ids
    ]
    q.scroll.side_effect = [(pts, None), ([], None), ([], None), ([], None)]
    q.retrieve.return_value = pts
    return q


def test_takedown_fails_closed_when_any_store_unavailable_or_audit_fails(tmp_path):
    # Unavailable Qdrant
    eng_no_q = CorpusTakedownEngine(
        qdrant_client=None,
        redis_client=_healthy_redis_mock(),
        supabase_client=_healthy_supabase_mock(),
        audit_log_path=tmp_path / "a1.jsonl",
    )
    eng_no_q._get_qdrant = lambda: None
    r1 = eng_no_q.takedown("v1", "legal")
    assert r1["success"] is False and r1["qdrant"]["error"] == "unavailable"

    # Unavailable Redis
    eng_no_r = CorpusTakedownEngine(
        qdrant_client=_healthy_qdrant_mock(),
        redis_client=None,
        supabase_client=_healthy_supabase_mock(),
        audit_log_path=tmp_path / "a2.jsonl",
    )
    eng_no_r._get_redis = lambda: None
    r2 = eng_no_r.takedown("v1", "legal")
    assert r2["success"] is False and r2["redis"]["error"] == "unavailable"

    # Unavailable Supabase
    eng_no_db = CorpusTakedownEngine(
        qdrant_client=_healthy_qdrant_mock(),
        redis_client=_healthy_redis_mock(),
        supabase_client=None,
        audit_log_path=tmp_path / "a3.jsonl",
    )
    eng_no_db._get_supabase = lambda: None
    r3 = eng_no_db.takedown("v1", "legal")
    assert r3["success"] is False and r3["database"]["error"] == "unavailable"

    # Audit log write failure (audit_log_path points to an existing directory)
    bad_audit = tmp_path / "audit_dir"
    bad_audit.mkdir()
    eng_bad_audit = CorpusTakedownEngine(
        qdrant_client=_healthy_qdrant_mock(),
        redis_client=_healthy_redis_mock(),
        supabase_client=_healthy_supabase_mock(),
        audit_log_path=bad_audit,
    )
    r4 = eng_bad_audit.takedown("v1", "legal")
    assert r4["audit_persisted"] is False and r4["success"] is False and "audit_error" in r4


def test_takedown_fails_closed_on_qdrant_alias_error_or_readback_mismatch(tmp_path):
    q = _healthy_qdrant_mock()
    q.get_aliases.side_effect = RuntimeError("qdrant alias api down")
    eng = CorpusTakedownEngine(
        qdrant_client=q,
        redis_client=_healthy_redis_mock(),
        supabase_client=_healthy_supabase_mock(),
        audit_log_path=tmp_path / "a.jsonl",
    )
    r1 = eng.takedown("v1", "legal")
    assert r1["success"] is False and r1["qdrant"]["error"] == "QdrantAliasError"

    # Readback mismatch after set_payload must fail closed
    q2 = _healthy_qdrant_mock(point_ids=["p1"])
    q2.retrieve.return_value = [
        SimpleNamespace(id="p1", payload={"quality_status": "active", "rights_status": "licensed"})
    ]
    eng2 = CorpusTakedownEngine(
        qdrant_client=q2,
        redis_client=_healthy_redis_mock(),
        supabase_client=_healthy_supabase_mock(),
        audit_log_path=tmp_path / "a2.jsonl",
    )
    r2 = eng2.takedown("v1", "legal")
    assert r2["success"] is False and r2["qdrant"]["error"] == "RuntimeError"
