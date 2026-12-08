"""Row 26.1.7: withdrawal fence on /api/ritual/today and local-review query.

Why: both routes served stored verbatim spans with no registry check, so a
taken-down source kept being served. The guard is patched at the route module
seam; the guard's own behaviour is covered in the chat_evidence tests.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import first_person_local_review as route
from app.api import ritual

POOL = tuple(
    {
        "text": f"Quote number {i} is long enough to pass.",
        "speaker": "Sri Krishnaji",
        "attribution": "t",
        "source_label": "s",
        "url": f"https://www.youtube.com/watch?v=vid{i}&t=5s",
        "kind": "verbatim_quote",
    }
    for i in range(4)
)


@pytest.fixture
def pool(monkeypatch):
    ritual._teaching_pool.cache_clear()
    ritual._safe_teaching_cache.clear()
    monkeypatch.setattr(ritual, "_teaching_pool", lambda: POOL)
    monkeypatch.setattr(ritual, "_teaching_for", lambda day: dict(POOL[1]))
    yield
    monkeypatch.undo()
    ritual._teaching_pool.cache_clear()


def _guard(withdrawn: set[str]):
    async def fake(clips, **_kw):
        return [c for c in clips if c["video_id"] not in withdrawn]

    return fake


def test_withdrawn_quote_skipped_to_next(monkeypatch, pool):
    monkeypatch.setattr(ritual, "filter_current_verbatim_clips", _guard({"vid1"}))
    out = asyncio.run(ritual._safe_teaching_for("2026-12-07"))
    assert out["url"].startswith("https://www.youtube.com/watch?v=vid2")


def test_all_withdrawn_serves_practice_prompt_not_quote(monkeypatch, pool):
    monkeypatch.setattr(
        ritual, "filter_current_verbatim_clips", _guard({f"vid{i}" for i in range(4)})
    )
    out = asyncio.run(ritual._safe_teaching_for("2026-12-07"))
    assert out["kind"] == "practice_prompt"


def test_guard_error_fails_closed(monkeypatch, pool):
    async def boom(clips, **_kw):
        raise RuntimeError("registry down")

    monkeypatch.setattr(ritual, "filter_current_verbatim_clips", boom)
    out = asyncio.run(ritual._safe_teaching_for("2026-12-07"))
    assert out["kind"] == "practice_prompt"


def test_safe_teaching_cached_within_ttl_then_rechecked(monkeypatch, pool):
    calls = []

    async def counting(clips, **_kw):
        calls.append(1)
        return clips

    monkeypatch.setattr(ritual, "filter_current_verbatim_clips", counting)
    clock = [1000.0]
    monkeypatch.setattr(ritual.time, "monotonic", lambda: clock[0])
    first = asyncio.run(ritual._safe_teaching_for("2026-12-07"))
    assert len(calls) == 1
    clock[0] += 60  # inside the 5-minute window: no guard call
    assert asyncio.run(ritual._safe_teaching_for("2026-12-07")) == first
    assert len(calls) == 1
    clock[0] += ritual._SAFE_TEACHING_TTL_S  # expired: re-checks (withdrawal takes effect)
    asyncio.run(ritual._safe_teaching_for("2026-12-07"))
    assert len(calls) == 2


def _Answer(citations):
    from services.first_person_local_review import LocalReviewAnswer

    return LocalReviewAnswer(
        answer_text="q",
        citations=citations,
        status="review_candidate",
        abstain_reason="none",
        metadata={},
    )


def _query(monkeypatch, citations, guard):
    from services import auth_service

    monkeypatch.setattr(route.settings, "first_person_local_review_enabled", True, raising=False)
    monkeypatch.setattr(route.settings, "is_production", False, raising=False)
    monkeypatch.setattr(auth_service.settings, "admin_user_ids", "adm", raising=False)

    class Svc:
        def query(self, *a, **k):
            return _Answer(citations)

    monkeypatch.setattr(route, "_build_service", lambda: Svc())
    monkeypatch.setattr("services.chat_evidence.filter_current_verbatim_clips", guard)
    app = FastAPI()
    app.include_router(route.router, prefix="/api")
    app.dependency_overrides[auth_service.get_current_user_from_supabase] = lambda: {
        "id": "adm",
        "is_superuser": True,
        "aal": "aal2",
    }
    return TestClient(app).post("/api/first-person/local-review/query", json={"query": "x"})


def test_local_review_withdrawn_citation_blocks_answer(monkeypatch):
    cites = [{"video_id": "a", "verbatim_text": "t"}, {"video_id": "b", "verbatim_text": "u"}]
    body = _query(monkeypatch, cites, _guard({"b"})).json()
    assert body["citations"] == [] and body["status"] == "abstained"


def test_local_review_current_citations_pass_and_error_fails_closed(monkeypatch):
    cites = [{"video_id": "a", "verbatim_text": "t"}]
    assert _query(monkeypatch, cites, _guard(set())).json()["citations"] == cites

    async def boom(clips, **_kw):
        raise RuntimeError("down")

    assert _query(monkeypatch, cites, boom).json()["citations"] == []
