"""Behavioral tests for Astra #1 (canonical scope propagation) and Astra #2/#4 route boundaries."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import tests.test_first_person_canonical_adapter as adapter_fixtures
from app.config import settings
from app.dependencies import get_container_async
from app.main import app
from domain.evidence_contract import EvidenceCandidate
from services import chat_evidence
from services.auth_service import get_optional_user
from services.first_person_pipeline import FirstPersonPipeline
from services.tenant_context import (
    TenantContext,
    TenantScopeError,
    get_corpus_id_from_user,
    require_governed_scope,
    resolve_corpus_scope,
    set_tenant_from_request,
)
from tests.test_first_person_canonical_adapter import (
    EVIDENCE_ID,
    SOURCE_ID,
    SOURCE_URL,
    VIDEO_ID,
    _active,
    _record,
    _span,
)
from tests.test_first_person_context_serving import (  # noqa: F401
    _reset_env,
    _synthetic_rights_register,
    make_test_context,
)

TEXT = (
    "Stillness reveals the movement of thought, and when you simply watch that movement "
    "without fighting it, the mind settles and the heart opens on its own."
)
ALT_TENANT = "non-default-tenant-y"
ALT_CORPUS = "non-default-corpus-x"


@pytest.fixture(autouse=True)
def _patch_fixture_text(monkeypatch):
    monkeypatch.setattr(adapter_fixtures, "TEXT", TEXT)
    TenantContext.reset()
    yield
    TenantContext.reset()


def _scoped_active(tenant_id: str = ALT_TENANT, corpus_id: str = ALT_CORPUS) -> EvidenceCandidate:
    return _active(
        provenance={
            "tenant_id": tenant_id,
            "corpus_id": corpus_id,
            "rights_basis_ref": "fixture-rights-decision",
            "speaker_evidence_ref": "fixture-speaker-review",
        }
    )


def _scoped_citation(
    *, tenant_id: str = ALT_TENANT, corpus_id: str = ALT_CORPUS, **overrides
) -> dict:
    span = _span()
    cit = {
        "evidence_id": EVIDENCE_ID,
        "source_id": SOURCE_ID,
        "tenant_id": tenant_id,
        "corpus_id": corpus_id,
        "source_version": "1",
        "teacher_id": "preethaji",
        "speaker": "Sri Preethaji",
        "speaker_verified": True,
        "voice_verification_method": "human_listen_v1",
        "is_verbatim": True,
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "first_person_eligible": True,
        "verbatim_text": TEXT,
        "text_snippet": TEXT,
        "transcript_hash": span.source_text_hash,
        "video_id": VIDEO_ID,
        "start_ms": span.start_ms,
        "end_ms": span.end_ms,
        "start_sec": span.start_ms // 1000,
        "end_sec": span.end_ms // 1000,
        "url": SOURCE_URL,
        "source_url": SOURCE_URL,
    }
    cit.update(overrides)
    return cit


@pytest.mark.asyncio
async def test_tenant_context_corpus_binding_and_enforce_fail_closed(monkeypatch):
    TenantContext.clear()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")

    with pytest.raises(TenantScopeError):
        require_governed_scope(ALT_TENANT, None)
    with pytest.raises(TenantScopeError):
        resolve_corpus_scope(tenant_id=ALT_TENANT, corpus_id=None)

    with TenantContext.scope(ALT_TENANT, corpus_id=ALT_CORPUS):
        assert TenantContext.get() == ALT_TENANT
        assert TenantContext.get_corpus() == ALT_CORPUS
        assert TenantContext.is_explicit() is True
        assert TenantContext.is_corpus_explicit() is True
        assert require_governed_scope() == (ALT_TENANT, ALT_CORPUS)
        assert resolve_corpus_scope() == (ALT_TENANT, ALT_CORPUS)

    # Inner scope without corpus_id must not inherit outer corpus_id
    with TenantContext.scope(ALT_TENANT, corpus_id=ALT_CORPUS):
        with TenantContext.scope("other-tenant"):
            assert TenantContext.is_corpus_explicit() is False
            with pytest.raises(TenantScopeError):
                require_governed_scope()

    req = Request({"type": "http", "method": "POST", "path": "/api/chat"})
    req.state.user = {
        "id": "u-scope",
        "email": "u@example.com",
        "tenant_id": ALT_TENANT,
        "app_metadata": {"corpus_id": ALT_CORPUS},
    }
    await set_tenant_from_request(req)
    assert TenantContext.get() == ALT_TENANT
    assert TenantContext.get_corpus() == ALT_CORPUS
    assert TenantContext.is_corpus_explicit() is True
    assert get_corpus_id_from_user({"id": "u1", "corpus_id": ALT_CORPUS}) == ALT_CORPUS


@pytest.mark.asyncio
async def test_chat_evidence_functions_propagate_and_enforce_non_default_scope(monkeypatch):
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")

    seen_calls: list[tuple[str | None, str | None, bool]] = []
    cand = _scoped_active(ALT_TENANT, ALT_CORPUS)

    async def _resolve(ids, *, tenant_id=None, corpus_id=None, require_explicit_scope=False):
        seen_calls.append((tenant_id, corpus_id, require_explicit_scope))
        if tenant_id == ALT_TENANT and corpus_id == ALT_CORPUS:
            return {eid: cand for eid in ids if eid == EVIDENCE_ID}
        return {}

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", _resolve)

    cit = _scoped_citation(tenant_id=ALT_TENANT, corpus_id=ALT_CORPUS)

    # Missing scope in enforce mode fails closed
    TenantContext.clear()
    assert await chat_evidence.citations_verdict([cit], verbatim=True) == (
        chat_evidence.REGISTRY_UNAVAILABLE
    )
    assert await chat_evidence.filter_current_verbatim_clips([cit]) == []

    # Correct non-default tenant + corpus succeeds and propagates explicit scope
    with TenantContext.scope(ALT_TENANT, corpus_id=ALT_CORPUS):
        assert (
            await chat_evidence.citations_verdict(
                [cit], verbatim=True, tenant_id=ALT_TENANT, corpus_id=ALT_CORPUS
            )
            == chat_evidence.CURRENT
        )
        assert await chat_evidence.filter_current_verbatim_clips(
            [cit], tenant_id=ALT_TENANT, corpus_id=ALT_CORPUS
        ) == [cit]
        assert await chat_evidence.response_evidence_current(
            {"citations": [cit], "related_clips": [cit], "route_metadata": {"fp_served": True}},
            tenant_id=ALT_TENANT,
            corpus_id=ALT_CORPUS,
        )
        assert await chat_evidence.pipeline_evidence_current(
            SimpleNamespace(
                citations=[cit],
                intent="QUERY",
                verification=None,
                route_metadata={"fp_served": True, "related_clips": [cit]},
            ),
            tenant_id=ALT_TENANT,
            corpus_id=ALT_CORPUS,
        )

    assert await chat_evidence.queued_evidence_current(
        {"citations": [cit], "route_metadata": {"fp_served": True}},
        {"id": "u-q", "tenant_id": ALT_TENANT, "corpus_id": ALT_CORPUS},
    )
    assert not await chat_evidence.queued_evidence_current(
        {"citations": [cit], "route_metadata": {"fp_served": True}},
        {"id": "u-q", "tenant_id": ALT_TENANT},  # missing corpus_id in enforce mode
    )

    # Wrong tenant or wrong corpus is denied
    with TenantContext.scope("wrong-tenant", corpus_id=ALT_CORPUS):
        assert not await chat_evidence.citations_current(
            [cit], verbatim=True, tenant_id="wrong-tenant", corpus_id=ALT_CORPUS
        )
        assert (
            await chat_evidence.filter_current_verbatim_clips(
                [cit], tenant_id="wrong-tenant", corpus_id=ALT_CORPUS
            )
            == []
        )
    with TenantContext.scope(ALT_TENANT, corpus_id="wrong-corpus"):
        assert not await chat_evidence.citations_current(
            [cit], verbatim=True, tenant_id=ALT_TENANT, corpus_id="wrong-corpus"
        )
        assert (
            await chat_evidence.filter_current_verbatim_clips(
                [cit], tenant_id=ALT_TENANT, corpus_id="wrong-corpus"
            )
            == []
        )

    # serve_first_person_with_current_evidence passes tenant_id & corpus_id on cached replay check
    stale_calls: list[dict] = []

    async def _serve(_p, **kw):
        stale_calls.append(kw)
        if kw.get("cache_bypass"):
            return SimpleNamespace(cached=False, citations=[cit], related_clips=[])
        return SimpleNamespace(
            cached=True,
            citations=[_scoped_citation(tenant_id=ALT_TENANT, corpus_id="wrong-corpus")],
            related_clips=[],
        )

    with TenantContext.scope(ALT_TENANT, corpus_id=ALT_CORPUS):
        res = await chat_evidence.serve_first_person_with_current_evidence(
            _serve, object(), tenant_id=ALT_TENANT, corpus_id=ALT_CORPUS
        )
    assert len(stale_calls) == 2
    assert stale_calls[1]["cache_bypass"] is True
    assert res.citations == [cit]
    assert all(call == (ALT_TENANT, ALT_CORPUS, True) for call in seen_calls[:5])


@pytest.mark.asyncio
async def test_log_mode_propagates_non_default_corpus_without_falling_back(monkeypatch):
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "log")
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)

    seen_scopes: list[tuple[str | None, str | None]] = []

    async def _resolve(ids, *, tenant_id=None, corpus_id=None, require_explicit_scope=False):
        seen_scopes.append((tenant_id, corpus_id))
        return {EVIDENCE_ID: _scoped_active(ALT_TENANT, ALT_CORPUS)}

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", _resolve)
    cit = _scoped_citation(tenant_id=ALT_TENANT, corpus_id=ALT_CORPUS)
    with TenantContext.scope(ALT_TENANT, corpus_id=ALT_CORPUS):
        ok = await chat_evidence.citations_current(
            [cit], verbatim=True, tenant_id=ALT_TENANT, corpus_id=ALT_CORPUS
        )
    assert ok is True
    assert seen_scopes == [(ALT_TENANT, ALT_CORPUS)]


def test_pipeline_constructs_per_request_scoped_context_store_without_leaking(monkeypatch):
    """Shared FirstPersonPipeline must build a per-request scoped store and never cache scope."""
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_collection", "governed_fp_ctx")
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")

    created_stores: list[tuple[str | None, str | None]] = []

    class _FakeContextStore:
        def __init__(self, client, collection, *, tenant_id=None, corpus_id=None, **_kw):
            self._client = client
            self._collection = collection
            self._tenant_id = tenant_id
            self._corpus_id = corpus_id
            created_stores.append((tenant_id, corpus_id))

        def retrieve(self, *args, **kwargs):
            return [make_test_context([_span()])]

    monkeypatch.setattr(
        "services.first_person_context_store.FirstPersonContextStore",
        _FakeContextStore,
    )
    monkeypatch.setattr(
        FirstPersonPipeline,
        "_load_canonical_rows",
        staticmethod(lambda ids: {EVIDENCE_ID: _record()}),
    )

    async def _resolve(ids, *, tenant_id=None, corpus_id=None, require_explicit_scope=False):
        assert require_explicit_scope is True
        return {EVIDENCE_ID: _scoped_active(tenant_id, corpus_id)}

    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _resolve)
    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", _resolve)

    legacy = MagicMock()
    legacy.collection = "first_person_v9"
    legacy._client = object()
    p = FirstPersonPipeline(store=legacy, serene_mind_engine=MagicMock())
    p._serene_mind.assess_distress.return_value = None

    # Request 1: (tenant-a, corpus-a)
    r1 = p.execute(
        query="What does stillness reveal?",
        query_dense_vector=[0.1] * 1024,
        teacher_id="preethaji",
        cache_bypass=True,
        tenant_id="tenant-a",
        corpus_id="corpus-a",
    )
    assert r1.citations and r1.citations[0]["tenant_id"] == "tenant-a"
    assert r1.citations[0]["corpus_id"] == "corpus-a"

    # Request 2 on SAME pipeline instance: (tenant-b, corpus-b)
    r2 = p.execute(
        query="What does stillness reveal?",
        query_dense_vector=[0.1] * 1024,
        teacher_id="preethaji",
        cache_bypass=True,
        tenant_id="tenant-b",
        corpus_id="corpus-b",
    )
    assert r2.citations and r2.citations[0]["tenant_id"] == "tenant-b"
    assert r2.citations[0]["corpus_id"] == "corpus-b"
    assert created_stores == [("tenant-a", "corpus-a"), ("tenant-b", "corpus-b")]
    assert p._context_store is None

    # Unscoped request in enforce mode fails closed
    TenantContext.clear()
    r3 = p.execute(
        query="What does stillness reveal?",
        query_dense_vector=[0.1] * 1024,
        teacher_id="preethaji",
        cache_bypass=True,
    )
    assert r3.status == "abstained"
    assert r3.citations == []


def test_first_person_query_route_enforce_non_default_scope_and_denial(monkeypatch):
    from app.api import first_person as fp_api

    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_collection", "governed_fp_ctx")
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")

    active_map = {EVIDENCE_ID: _scoped_active(ALT_TENANT, ALT_CORPUS)}
    seen_resolve: list[tuple[str | None, str | None]] = []

    async def _resolve(ids, *, tenant_id=None, corpus_id=None, require_explicit_scope=False):
        seen_resolve.append((tenant_id, corpus_id))
        assert require_explicit_scope is True
        return {eid: active_map[eid] for eid in ids if eid in active_map}

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", _resolve)
    monkeypatch.setattr("services.evidence_governance.resolve_active_candidates", _resolve)
    monkeypatch.setattr(
        FirstPersonPipeline,
        "_load_canonical_rows",
        staticmethod(lambda ids: {EVIDENCE_ID: _record()}),
    )

    class _FakeContextStore:
        def __init__(self, client, collection, *, tenant_id=None, corpus_id=None, **_kw):
            self._tenant_id = tenant_id
            self._corpus_id = corpus_id

        def retrieve(self, *args, **kwargs):
            return [make_test_context([_span()])]

    monkeypatch.setattr(
        "services.first_person_context_store.FirstPersonContextStore",
        _FakeContextStore,
    )

    pipe = FirstPersonPipeline(
        store=MagicMock(collection="first_person_v9", _client=object()),
        serene_mind_engine=MagicMock(),
    )
    pipe._serene_mind.assess_distress.return_value = None
    monkeypatch.setattr(fp_api, "_pipeline", lambda *a, **k: pipe)
    monkeypatch.setattr(
        "services.first_person_llm_provider.resolve_first_person_llm", lambda _c: None
    )

    container = SimpleNamespace(
        embedding=SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1] * 1024, "sparse": {}})
        ),
        guardrails=SimpleNamespace(check_output=AsyncMock(return_value={"blocked": False})),
        serene_mind=pipe._serene_mind,
        translation=None,
    )
    current_user: dict = {"id": "user-1", "tenant_id": ALT_TENANT, "corpus_id": ALT_CORPUS}
    app.dependency_overrides[get_container_async] = lambda: container
    app.dependency_overrides[get_optional_user] = lambda: current_user
    try:
        client = TestClient(app)

        # 1. Valid non-default tenant + corpus succeeds
        resp = client.post(
            "/api/first-person/query",
            json={"query": "What does stillness reveal?", "teacher_id": "preethaji"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "weak_match"
        assert body["answer_text"] == TEXT
        assert body["citations"][0]["source_id"] == SOURCE_ID
        assert all(s == (ALT_TENANT, ALT_CORPUS) for s in seen_resolve)

        # 2. Wrong tenant -> denied (abstained, zero citations)
        current_user = {"id": "user-1", "tenant_id": "wrong-tenant", "corpus_id": ALT_CORPUS}
        wrong_t = client.post(
            "/api/first-person/query",
            json={"query": "What does stillness reveal?", "teacher_id": "preethaji"},
        )
        assert wrong_t.status_code == 200
        assert wrong_t.json()["status"] == "abstained"
        assert wrong_t.json()["citations"] == []

        # 3. Wrong corpus -> denied (abstained, zero citations)
        current_user = {"id": "user-1", "tenant_id": ALT_TENANT, "corpus_id": "wrong-corpus"}
        wrong_c = client.post(
            "/api/first-person/query",
            json={"query": "What does stillness reveal?", "teacher_id": "preethaji"},
        )
        assert wrong_c.status_code == 200
        assert wrong_c.json()["status"] == "abstained"
        assert wrong_c.json()["citations"] == []

        # 4. Missing corpus_id in enforce mode -> 403 fail closed
        current_user = {"id": "user-1", "tenant_id": ALT_TENANT}
        missing = client.post(
            "/api/first-person/query",
            json={"query": "What does stillness reveal?", "teacher_id": "preethaji"},
        )
        assert missing.status_code == 403
    finally:
        app.dependency_overrides.pop(get_container_async, None)
        app.dependency_overrides.pop(get_optional_user, None)


def test_reentered_scope_keeps_user_corpus_for_final_evidence_check(monkeypatch):
    """Review 2026-12-08: stream/queued delivery re-enters TenantContext.scope; without the
    user's corpus claim it reset to the default corpus and checked evidence there."""
    from app.config import settings
    from services.chat_evidence import _resolve_scope_for_check
    from services.tenant_context import TenantContext, explicit_corpus_id_from_user

    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    user = {"id": "u", "app_metadata": {"tenant_id": "t-x", "corpus_id": "corpus-x"}}
    assert explicit_corpus_id_from_user(user) == "corpus-x"
    assert explicit_corpus_id_from_user({"id": "u"}) is None
    with TenantContext.scope("t-x", corpus_id=explicit_corpus_id_from_user(user)):
        tenant, corpus, conflict, missing = _resolve_scope_for_check()
    assert (tenant, corpus, conflict, missing) == ("t-x", "corpus-x", False, False)
    # No corpus claim in enforce mode: missing scope, never a silent default.
    with TenantContext.scope("t-x", corpus_id=explicit_corpus_id_from_user({"id": "u"})):
        assert _resolve_scope_for_check()[3] is True
