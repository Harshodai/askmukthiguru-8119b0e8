from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.memory import ComprehensionFeedback, record_feedback
from app.config import settings
from services.first_person_pipeline import FirstPersonPipeline
from services.seeker.consent import comprehension_diversity_signals, export_comprehension_signals
from services.tenant_context import TenantContext

USER = "11111111-1111-1111-1111-111111111111"


@pytest.mark.asyncio
async def test_feedback_uses_current_evidence_and_active_receipt(monkeypatch):
    monkeypatch.setattr(settings, "seeker_comprehension_recovery_enabled", True)
    db = MagicMock()
    container = SimpleNamespace(
        supabase_client=db,
        memory_outbox=SimpleNamespace(active_consent=AsyncMock(return_value={"id": "active"})),
    )
    data = ComprehensionFeedback(evidence_id="a", signal="needs_example", incognito=False)
    user = {"id": USER}
    with patch(
        "services.evidence_governance.resolve_active_candidates",
        AsyncMock(return_value={"a": object()}),
    ):
        assert await record_feedback(data, user, container) == {"recorded": True}
    insert = db.table.return_value.insert
    row = insert.call_args.args[0]
    assert row["consent_receipt_id"] == "active" and row["user_id"] == USER
    assert row["strategy_used"] == "explicit_feedback"
    with patch(
        "services.evidence_governance.resolve_active_candidates", AsyncMock(return_value={})
    ):
        with pytest.raises(HTTPException) as stale:
            await record_feedback(data, user, container)
    assert stale.value.status_code == 409
    with pytest.raises(HTTPException) as private:
        await record_feedback(data.model_copy(update={"incognito": True}), user, container)
    assert private.value.status_code == 403
    assert insert.call_count == 1


@pytest.mark.asyncio
async def test_next_question_prioritizes_other_eligible_passage(monkeypatch):
    monkeypatch.setattr(settings, "seeker_comprehension_recovery_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_seen_rerank_enabled", False)
    db = MagicMock()
    query = db.table.return_value.select.return_value
    query.eq.return_value = query
    query.order.return_value = query
    query.limit.return_value = query
    query.execute.return_value.data = [
        {"evidence_id": "a", "signal_type": "needs_example"},
        {"evidence_id": "b", "signal_type": "understood"},
        {"evidence_id": "b", "signal_type": "needs_example"},
    ]
    container = SimpleNamespace(
        supabase_client=db,
        memory_outbox=SimpleNamespace(active_consent=AsyncMock(return_value={"id": "receipt"})),
    )
    with TenantContext.scope("tenant"):
        ids = await comprehension_diversity_signals(SimpleNamespace(user_id=USER), container)
    assert ids == ["a"]
    assert [c.args for c in query.eq.call_args_list][:3] == [
        ("user_id", USER),
        ("tenant_id", "tenant"),
        ("consent_receipt_id", "receipt"),
    ]
    contexts = [SimpleNamespace(spans=[SimpleNamespace(evidence_id=i)]) for i in ("a", "b")]
    assert (
        FirstPersonPipeline._seen_contexts_last(contexts, {"deprioritize_evidence_ids": ids})
        == contexts[::-1]
    )
    assert (
        await comprehension_diversity_signals(
            SimpleNamespace(user_id=USER, incognito=True), container
        )
        == []
    )


@pytest.mark.asyncio
async def test_export_reads_every_scoped_page():
    db = MagicMock()
    query = db.table.return_value.select.return_value
    query.eq.return_value = query
    query.order.return_value = query
    query.gt.return_value = query
    query.limit.return_value = query
    query.execute.side_effect = [
        SimpleNamespace(data=[], count=None),
        SimpleNamespace(
            data=[{"id": f"{index:040d}", "signal_type": "understood"} for index in range(500)]
        ),
        SimpleNamespace(data=[]),
    ]
    assert len(await export_comprehension_signals(db, USER, "tenant")) == 500
    assert [call.args for call in query.gt.call_args_list] == [
        ("id", "0000000000000000000000000000000000000499")
    ]
