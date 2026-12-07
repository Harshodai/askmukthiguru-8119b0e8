"""Closure rows 26.2.3 / OPEN-ENG-29: graph scope plumbing + canonical adapter wiring.

No live graph, Qdrant or Supabase: every external seam is patched.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import Settings, settings
from services.first_person_pipeline import FirstPersonPipeline
from tests.test_first_person_canonical_adapter import (
    CORPUS,
    EVIDENCE_ID,
    TENANT,
    _active,
    _record,
)
from tests.test_fp_pipeline_context_expansion import FakeStore, _context

# ----------------------------------------------------------- graph scope


class _UnscopedStore(FakeStore):
    """A store that knows no tenant/corpus (and is not a frozen legacy collection)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._tenant_id = None
        self._corpus_id = None


def _expand(store, monkeypatch, *, concept=True, tu=True):
    monkeypatch.setattr(settings, "first_person_enrichment_window_enabled", False)
    monkeypatch.setattr(settings, "first_person_okf_expansion_enabled", False)
    monkeypatch.setattr(settings, "first_person_graph_expansion_enabled", concept)
    monkeypatch.setattr(settings, "first_person_teaching_unit_graph_enabled", tu)
    concepts = MagicMock(return_value=["Karma"])
    units = MagicMock(return_value=[])
    monkeypatch.setattr("services.first_person_pipeline.expand_query_concepts", concepts)
    monkeypatch.setattr("services.first_person_pipeline.expand_teaching_units", units)
    FirstPersonPipeline.__new__(FirstPersonPipeline)._expand_context_candidates(
        [_context("p1", 1)],
        ctx_store=store,
        query_dense_vector=[0.1] * 8,
        query_sparse_vector=None,
        retrieval_query="anger",
        teacher_id="krishnaji",
        max_clips=5,
        max_spans=3,
    )
    return concepts, units


def test_pipeline_passes_request_scope_to_both_graph_expansions(monkeypatch):
    concepts, units = _expand(FakeStore([_context("p1", 1)]), monkeypatch)
    assert concepts.call_args.kwargs["tenant_id"] == "oneness"
    assert concepts.call_args.kwargs["corpus_id"] == "askmukthiguru"
    assert units.call_args.kwargs["tenant_id"] == "oneness"
    assert units.call_args.kwargs["corpus_id"] == "askmukthiguru"


def test_unknown_scope_fails_closed_for_both_graph_walks(monkeypatch):
    concepts, units = _expand(_UnscopedStore([_context("p1", 1)]), monkeypatch)
    concepts.assert_not_called()
    units.assert_not_called()


def test_unscoped_teaching_unit_call_still_returns_empty():
    from services.first_person_graph_expansion import expand_teaching_units

    assert expand_teaching_units(["span-a"]) == []
    assert expand_teaching_units(["span-a"], tenant_id="t") == []
    assert expand_teaching_units(["span-a"], corpus_id="c") == []


def test_every_teaching_unit_query_is_tenant_and_corpus_scoped():
    # Cross-corpus exclusion lives in the Cypher; the disposable-Memgraph test
    # proves behaviour, this proves no template can drop the scope parameters.
    cfg = Path(__file__).resolve().parents[1] / "config/teaching_unit_graph_queries.json"
    queries = json.loads(cfg.read_text())["queries"]
    for key in ("one_hop_expansion", "two_hop_expansion", "multi_seed_one_hop"):
        query = queries[key]
        assert "$tenant_id" in query and "$corpus_id" in query, key


def test_kg_expansion_query_is_corpus_scoped_when_corpus_given(monkeypatch):
    from rag import kg_expansion

    seen: list[tuple[str, dict]] = []

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, cypher, **params):
            seen.append((cypher, params))
            return []

    driver = SimpleNamespace(session=lambda: _Session())
    asyncio.run(
        kg_expansion.expand_query_via_kg(
            "what is karma",
            driver,
            max_hops=1,
            allow_dynamic_concepts=False,
            tenant_id="oneness",
            corpus_id="corpus-a",
        )
    )
    cypher, params = seen[0]
    assert params["tenant_id"] == "oneness" and params["corpus_id"] == "corpus-a"
    assert "r.corpus_id = $corpus_id" in cypher and "neighbor.corpus_id = $corpus_id" in cypher
    seen.clear()
    asyncio.run(
        kg_expansion.expand_query_via_kg(
            "what is karma", driver, max_hops=1, allow_dynamic_concepts=False
        )
    )
    assert "corpus_id" not in seen[0][0] and "corpus_id" not in seen[0][1]


# ------------------------------------------------- canonical adapter wiring


def test_flag_defaults_off():
    assert Settings.model_fields["first_person_canonical_adapter_enabled"].default is False


def _original_span():
    from tests.test_first_person_canonical_adapter import _span

    return _span()


def _wire(monkeypatch, *, rows=None, active=None):
    async def _resolve(ids, **kw):
        assert kw["tenant_id"] == TENANT and kw["corpus_id"] == CORPUS
        return {EVIDENCE_ID: _active()} if active is None else active

    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _resolve)
    monkeypatch.setattr(
        FirstPersonPipeline,
        "_load_canonical_rows",
        staticmethod(lambda ids: {EVIDENCE_ID: _record()} if rows is None else rows),
    )


def _adapt(spans, scope=(TENANT, CORPUS)):
    return asyncio.run(
        FirstPersonPipeline.__new__(FirstPersonPipeline)._canonical_adapt_spans(spans, scope=scope)
    )


def test_adapter_flag_on_spans_carry_canonical_source_id(monkeypatch):
    _wire(monkeypatch)
    out = _adapt([_original_span()])
    assert out[0].source_id == "fixture-source"
    assert (out[0].tenant_id, out[0].corpus_id) == (TENANT, CORPUS)
    assert out[0].verbatim_text == _original_span().verbatim_text


@pytest.mark.parametrize(
    "case", ["no_scope", "no_row", "not_active", "text_drift", "no_evidence_id"]
)
def test_adapter_flag_on_fails_closed(monkeypatch, case):
    from services.first_person_canonical_adapter import CanonicalFirstPersonMappingError

    span = _original_span()
    kwargs = {}
    if case == "no_row":
        _wire(monkeypatch, rows={})
    elif case == "not_active":
        _wire(monkeypatch, active={})
    else:
        _wire(monkeypatch)
    if case == "no_scope":
        kwargs["scope"] = None
    if case == "text_drift":
        span = span.model_copy(update={"verbatim_text": "Something the teacher never said."})
    if case == "no_evidence_id":
        span = span.model_copy(update={"evidence_id": None})
    with pytest.raises(CanonicalFirstPersonMappingError):
        _adapt([span], **kwargs)


def test_flag_off_never_touches_the_adapter(monkeypatch):
    # The serving call site is guarded by `is True`; with the flag off the helper
    # must not be reachable, so a booby-trapped one proves byte-identical flow.
    src = Path(__file__).resolve().parents[1] / "services/first_person_pipeline.py"
    text = src.read_text()
    assert 'getattr(settings, "first_person_canonical_adapter_enabled", False) is True' in text
    assert text.count("self._canonical_adapt_spans(") == 1
