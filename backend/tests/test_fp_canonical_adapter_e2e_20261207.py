"""Flag-on/off end-to-end through FirstPersonPipeline.execute (OPEN-ENG-29).

Same seams as tests/test_first_person_context_serving.py (mock context store,
patched rights/YouTube checks); the canonical registry reads are patched.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

import tests.test_first_person_canonical_adapter as adapter_fixtures
from app.config import settings
from domain.first_person_context import clip_text_hash
from services.first_person_pipeline import FirstPersonPipeline
from tests.test_first_person_canonical_adapter import (
    CORPUS,
    EVIDENCE_ID,
    TENANT,
    _active,
    _record,
    _span,
)

# Reuse the serving suite's autouse fixtures (harness on, rights/YouTube patched).
from tests.test_first_person_context_serving import (  # noqa: F401
    _reset_env,
    _synthetic_rights_register,
    make_test_context,
)

# The adapter fixtures' one-liner fails the Tier-2 content gate (>= 15 words), so
# serve a longer quote; their builders read TEXT at call time, so patching it is enough.
TEXT = (
    "Stillness reveals the movement of thought, and when you simply watch that movement "
    "without fighting it, the mind settles and the heart opens on its own."
)


@pytest.fixture(autouse=True)
def _long_text(monkeypatch):
    monkeypatch.setattr(adapter_fixtures, "TEXT", TEXT)


def _pipeline(monkeypatch, *, flag: bool, rows=None, active=None):
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", flag)

    async def _resolve(ids, **kw):
        return {EVIDENCE_ID: _active()} if active is None else active

    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _resolve)
    monkeypatch.setattr(
        FirstPersonPipeline,
        "_load_canonical_rows",
        staticmethod(lambda ids: {EVIDENCE_ID: _record()} if rows is None else rows),
    )

    # citations_current is the existing delivery fence; this suite is about the adapter.
    async def _current(*a, **k):
        return True

    monkeypatch.setattr("services.chat_evidence.citations_current", _current)

    store = Mock()
    store.retrieve.return_value = [make_test_context([_span()])]
    # Explicit scope on the store, as a real scoped FirstPersonContextStore has.
    store._tenant_id, store._corpus_id = TENANT, CORPUS
    store._is_frozen_legacy_pnk_collection = lambda: False
    legacy = Mock()
    legacy.search_hybrid.return_value = []
    legacy.collection = "first_person_v9"
    p = FirstPersonPipeline(store=legacy, serene_mind_engine=Mock(), context_store=store)
    p._serene_mind.assess_distress.return_value = None
    return p


def _run(p):
    return p.execute(
        query="What does stillness reveal?",
        query_dense_vector=[0.1] * 1024,
        teacher_id="preethaji",
        cache_bypass=True,
    )


def test_flag_off_baseline_serves_without_source_id(monkeypatch):
    result = _run(_pipeline(monkeypatch, flag=False))
    # No calibration profile => served as "weak_match" (related, not direct).
    assert result.status == "weak_match"
    assert result.answer_text == TEXT
    # Today's behaviour: the span as retrieved carries no canonical source_id.
    assert "source_id" not in result.citations[0]


def test_flag_on_valid_canonical_row_serves_with_canonical_source_id(monkeypatch):
    on = _run(_pipeline(monkeypatch, flag=True))
    off = _run(_pipeline(monkeypatch, flag=False))
    assert on.status == "weak_match" and on.answer_text == TEXT
    cit = on.citations[0]
    assert cit["source_id"] == "fixture-source"
    assert (cit["tenant_id"], cit["corpus_id"]) == (TENANT, CORPUS)
    # Same quote, same window; the adapter adds identity, it never alters content.
    for key in ("verbatim_text", "start_ms", "end_ms", "video_id", "source_span_id"):
        assert cit[key] == off.citations[0][key]


DRIFT = "Stillness reveals a different thought entirely, and the quote no longer matches."


@pytest.mark.parametrize("case", ["missing_row", "inactive", "drifted_text"])
def test_flag_on_missing_or_drifted_registry_abstains(monkeypatch, case):
    kwargs = {}
    if case == "missing_row":
        kwargs["rows"] = {}
    elif case == "inactive":
        kwargs["active"] = {}
    else:
        drifted = _span(verbatim_text=DRIFT, source_text_hash=clip_text_hash(DRIFT))
        kwargs["rows"] = {
            EVIDENCE_ID: _record(
                provenance={
                    "source_artifact_sha256": _record().provenance["source_artifact_sha256"],
                    "first_person_span": drifted.model_dump(mode="json"),
                }
            )
        }
    result = _run(_pipeline(monkeypatch, flag=True, **kwargs))
    assert result.citations == []
    assert result.answer_text == "No verified first-person discourse found for this question."


def test_flag_on_registry_timeout_abstains(monkeypatch):
    """A hung registry read must fail closed (reason canonical_adapter), not hang."""
    import asyncio

    p = _pipeline(monkeypatch, flag=True)
    monkeypatch.setattr("services.first_person_pipeline._CANONICAL_ADAPTER_TIMEOUT_S", 0.05)

    async def _hang(ids, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _hang)
    result = _run(p)
    assert result.citations == []
    assert result.answer_text == "No verified first-person discourse found for this question."
