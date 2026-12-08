"""Assistant corpus must not silently override the user's corpus claim (PR #133 review P3).

Why: the assistant's resolved corpus used to win over the user's/TenantContext corpus with no
check, so retrieval ran on one corpus while the final evidence check re-entered another. A
conflicting assistant is now refused like an unresolved one, and an assistant scope applies only
when ``assistant_authorized`` is explicitly True (a missing flag is not consent).
Pure unit tests over the real helpers; no stores involved.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.pipeline.pipeline_coordinator import _assistant_corpus_conflicts
from app.pipeline.stages.cache_stage import _cache_scope_from_ctx
from app.pipeline.stages.first_person_bridge import _resolve_bridge_scope
from services.tenant_context import TenantContext


def _resolution(corpus: str | None) -> SimpleNamespace:
    return SimpleNamespace(scope=SimpleNamespace(corpus_id=corpus))


def _user(corpus: str | None = None) -> dict:
    user = {"sub": "u1", "tenant_id": "oneness"}
    if corpus:
        user["corpus_id"] = corpus
    return user


@pytest.mark.parametrize(
    ("assistant", "user_corpus", "conflict"),
    [
        ("corpus-b", "corpus-a", True),  # explicit disagreement: refuse
        ("corpus-a", "corpus-a", False),  # agreement
        ("corpus-b", None, False),  # user makes no claim: assistant scopes the request
        (None, "corpus-a", False),  # assistant has no corpus
        ("  ", "corpus-a", False),  # blank corpus is no corpus
    ],
)
def test_conflict_against_user_claim(assistant, user_corpus, conflict):
    assert _assistant_corpus_conflicts(_resolution(assistant), _user(user_corpus)) is conflict


def test_conflict_against_explicit_tenant_context():
    with TenantContext.scope("oneness", corpus_id="corpus-a"):
        assert _assistant_corpus_conflicts(_resolution("corpus-b"), _user()) is True
        assert _assistant_corpus_conflicts(_resolution("corpus-a"), _user()) is False


def _ctx(**overrides) -> SimpleNamespace:
    base = {
        "user": _user("corpus-a"),
        "assistant_scope": SimpleNamespace(corpus_id="corpus-b"),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_cache_scope_ignores_assistant_scope_without_explicit_authorization():
    # No assistant_authorized attribute at all: the user's corpus, not the assistant's.
    assert _cache_scope_from_ctx(_ctx())[1] == "corpus-a"
    assert _cache_scope_from_ctx(_ctx(assistant_authorized=True))[1] == "corpus-b"


def test_bridge_scope_ignores_assistant_scope_without_explicit_authorization():
    assert _resolve_bridge_scope(_ctx())[1] == "corpus-a"
    assert _resolve_bridge_scope(_ctx(assistant_authorized=True))[1] == "corpus-b"
