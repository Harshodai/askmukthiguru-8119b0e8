"""Offline tests for ADR G8 (first-person span scope) and G14 (legacy chat fence).

OPEN-ENG-29 / OPEN-ENG-35. The real-store proof is in
``tests/integration/test_multiguru_evidence_disposable.py``; these pin the logic
with fakes only, so they prove wiring and rules, not store behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client.http.models import FieldCondition, Filter, IsEmptyCondition

from services import chat_evidence
from services.chat_evidence import CanonicalRegistryUnavailable
from services.first_person_context_store import (
    FirstPersonContextStore,
    FirstPersonContextStoreError,
)
from services.first_person_scope import FirstPersonScopeError, span_in_scope, span_scope
from services.tenant_context import TenantContext

URL = "https://www.youtube.com/watch?v=abcdefghijk"


# ------------------------------------------------------------------ G8: scope rules
def test_unscoped_span_maps_to_default_only_on_frozen_collection():
    scope = span_scope({"source_url": URL}, frozen_legacy=True)
    assert (scope.tenant_id, scope.corpus_id) == ("oneness", "askmukthiguru")
    assert scope.from_frozen_default is True
    assert scope.source_id  # derived from the bare watch URL, same as the registry
    with pytest.raises(FirstPersonScopeError):
        span_scope({"source_url": URL}, frozen_legacy=False)


def test_half_scope_and_source_mismatch_are_refused_not_completed():
    with pytest.raises(FirstPersonScopeError):
        span_scope({"tenant_id": "t"}, frozen_legacy=True)
    with pytest.raises(FirstPersonScopeError):  # canonical span without a source_id
        span_scope({"tenant_id": "t", "corpus_id": "c"}, frozen_legacy=False)
    with pytest.raises(FirstPersonScopeError):
        span_scope(
            {"tenant_id": "t", "corpus_id": "c", "source_id": "x", "source_url": URL},
            frozen_legacy=True,
        )


def test_scoped_span_is_served_only_in_its_own_scope():
    span = {"tenant_id": "tenant-b", "corpus_id": "corp-b", "source_id": "sid"}
    assert span_in_scope(span, tenant_id="tenant-b", corpus_id="corp-b", frozen_legacy=False)
    assert not span_in_scope(span, tenant_id="oneness", corpus_id="corp-b", frozen_legacy=False)
    assert not span_in_scope(
        span, tenant_id="tenant-b", corpus_id="askmukthiguru", frozen_legacy=False
    )
    # A scoped span is never default-mapped: it does not leak into the default tenant.
    assert not span_in_scope(
        span, tenant_id="oneness", corpus_id="askmukthiguru", frozen_legacy=True
    )


def _store(monkeypatch, *, frozen: bool, **kw) -> FirstPersonContextStore:
    store = FirstPersonContextStore(SimpleNamespace(), "fp_scope_fixture", **kw)
    monkeypatch.setattr(store, "_is_frozen_legacy_pnk_collection", lambda: frozen)
    return store


def _captured_filter(monkeypatch, store: FirstPersonContextStore, **retrieve_kw) -> Filter:
    seen: dict[str, Any] = {}

    def fake_query_groups(*_a, query_filter, **_k):
        seen["filter"] = query_filter
        return []

    monkeypatch.setattr(store, "_query_groups", fake_query_groups)
    monkeypatch.setattr(
        "services.first_person_context_store.blocked_video_ids_or_none", lambda: frozenset()
    )
    store.retrieve([0.1], **retrieve_kw)
    return seen["filter"]


def test_non_frozen_read_requires_explicit_scope_and_filters_on_it(monkeypatch):
    TenantContext.clear()
    with pytest.raises(ValueError, match="explicit tenant_id and corpus_id"):
        _captured_filter(monkeypatch, _store(monkeypatch, frozen=False), guru_id="shared")
    store = _store(monkeypatch, frozen=False, tenant_id="tenant-b", corpus_id="corp-b")
    must = _captured_filter(monkeypatch, store, guru_id=None).must
    exact = {c.key: c.match.value for c in must if isinstance(c, FieldCondition)}
    assert exact["tenant_id"] == "tenant-b" and exact["corpus_id"] == "corp-b"


def test_frozen_read_matches_default_scope_or_unscoped_legacy_points(monkeypatch):
    TenantContext.clear()
    store = _store(monkeypatch, frozen=True)
    nested = [c for c in _captured_filter(monkeypatch, store).must if isinstance(c, Filter)]
    keys = set()
    for flt in nested:
        assert any(isinstance(c, IsEmptyCondition) for c in flt.should)
        exact = [c for c in flt.should if isinstance(c, FieldCondition)]
        keys.add(exact[0].key)
        assert exact[0].match.value in ("oneness", "askmukthiguru")
    assert keys == {"tenant_id", "corpus_id"}


def test_write_fence_requires_full_scope_off_the_frozen_collection(monkeypatch):
    span = SimpleNamespace(
        source_span_id="s1",
        to_payload=lambda: {"source_url": URL, "tenant_id": "tenant-b"},
    )
    with pytest.raises(FirstPersonContextStoreError, match="requires tenant_id, corpus_id"):
        _store(monkeypatch, frozen=False)._assert_span_scope_writable(span)
    foreign = SimpleNamespace(
        source_span_id="s2",
        to_payload=lambda: {"tenant_id": "tenant-b", "corpus_id": "corp-b", "source_url": URL},
    )
    with pytest.raises(FirstPersonContextStoreError, match="outside the default"):
        _store(monkeypatch, frozen=True)._assert_span_scope_writable(foreign)


# ------------------------------------------------------------------ G14: legacy fence
class _Registry:
    """PostgREST-shaped fake of ``source_releases`` (rows pre-filtered like the real query)."""

    def __init__(self, rows=None, fail=False):
        self.rows, self.fail, self.queries = rows or [], fail, []

    def table(self, _name):
        return self

    def select(self, *_a):
        return self

    def in_(self, _col, urls):
        self.queries.append(list(urls))
        return self

    def eq(self, *_a):
        return self

    def execute(self):
        if self.fail:
            raise OSError("registry down")
        return SimpleNamespace(data=self.rows)


def _release(**kw):
    base = {
        "source_url": URL,
        "status": "active",
        "withdrawn_at": None,
        "rights_status": "licensed",
        "tenant_id": "oneness",
    }
    return {**base, **kw}


def _clip(**kw):
    return {"video_id": "abcdefghijk", "verbatim_text": "x", **kw}


@pytest.fixture
def registry(monkeypatch):
    TenantContext.clear()
    reg = _Registry()
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: reg)
    return reg


@pytest.mark.parametrize(
    ("rows", "served"),
    [
        ([], True),  # never released: legacy freeze still serves it
        ([_release()], True),  # live release
        ([_release(withdrawn_at="2026-12-06T00:00:00Z")], False),  # withdrawn
        ([_release(rights_status="revoked")], False),  # un-licensed
        (
            [_release(status="superseded", rights_status="quarantined")],
            False,
        ),  # no live release left
        (
            [_release(status="superseded"), _release(status="active")],
            True,
        ),  # superseded by a live one
        ([_release(status="pending")], True),  # not yet a serving decision
        ([_release(withdrawn_at="x", tenant_id="other-tenant")], True),  # I7: other tenant's act
    ],
)
def test_legacy_clip_follows_registry_release_state(registry, rows, served):
    registry.rows = rows
    kept = chat_evidence.filter_current_verbatim_clips_sync([_clip()])
    assert bool(kept) is served


def test_legacy_clip_outside_scope_is_refused_without_registry(registry):
    keep = _clip()
    # A foreign corpus is caught by the legacy fence; a foreign tenant already flips the
    # path to canonical enforcement, which has no evidence_id to resolve and serves nothing.
    assert chat_evidence.filter_current_verbatim_clips_sync([_clip(corpus_id="other-corpus")]) == []
    assert chat_evidence.filter_current_verbatim_clips_sync([_clip(tenant_id="other-tenant")]) == []
    assert chat_evidence.filter_current_verbatim_clips_sync([keep]) == [keep]


def test_registry_outage_fails_closed_and_is_labelled(registry):
    registry.fail = True
    assert chat_evidence.filter_current_verbatim_clips_sync([_clip()]) == []
    with pytest.raises(CanonicalRegistryUnavailable):
        chat_evidence.filter_current_verbatim_clips_sync([_clip()], raise_on_unavailable=True)


@pytest.mark.asyncio
async def test_async_filter_and_cached_citation_verdict_use_the_same_fence(registry):
    registry.rows = [_release(withdrawn_at="2026-12-06T00:00:00Z")]
    assert await chat_evidence.filter_current_verbatim_clips([_clip()]) == []
    assert await chat_evidence.citations_verdict([_clip()]) == chat_evidence.STALE_OR_WITHDRAWN
    registry.fail = True
    assert await chat_evidence.citations_verdict([_clip()]) == chat_evidence.REGISTRY_UNAVAILABLE
    registry.rows, registry.fail = [_release()], False
    assert await chat_evidence.citations_verdict([_clip()]) == chat_evidence.CURRENT
    # Non-teaching citations (no video_id) are not fenced.
    assert await chat_evidence.citations_verdict(["https://example.org/page"]) == "current"


def test_citation_scope_must_match_registry_row():
    record = SimpleNamespace(
        source_id="sid",
        rights_status="licensed",
        source_version="1",
        source_url=URL,
        provenance={"tenant_id": "tenant-b", "corpus_id": "corp-b"},
        teacher_id="t",
        speaker_verified=True,
        content_hash="h",
    )
    base = {"source_id": "sid", "source_version": "1", "source_url": URL, "teacher_id": "t"}
    base |= {"speaker_verified": True, "content_hash": "h"}
    ok = {**base, "tenant_id": "tenant-b", "corpus_id": "corp-b"}
    assert chat_evidence._current(ok, record, verbatim=False)
    assert not chat_evidence._current({**ok, "tenant_id": "oneness"}, record, verbatim=False)
    assert not chat_evidence._current({**ok, "corpus_id": "askmukthiguru"}, record, verbatim=False)


def test_missing_registry_client_fails_closed_only_in_governed_posture(monkeypatch):
    from app.config import settings

    TenantContext.clear()
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: None)
    # Dev/offline posture: nothing to consult, the clip is still served (warned).
    assert chat_evidence.filter_current_verbatim_clips_sync([_clip()]) == [_clip()]
    # Governed posture: no registry client is an outage, never a pass.
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    assert chat_evidence.filter_current_verbatim_clips_sync([_clip()]) == []
    with pytest.raises(CanonicalRegistryUnavailable):
        chat_evidence.filter_current_verbatim_clips_sync([_clip()], raise_on_unavailable=True)
