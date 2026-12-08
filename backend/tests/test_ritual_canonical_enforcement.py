"""Ritual quote under canonical evidence enforcement (invariants 1, 2, 12).

Why: the OKF cluster quotes have no canonical evidence_id, so under enforcement the guard
refused them all. With enforcement on, today's quote must come from governed evidence
(the same reader/guard as /api/teachings/library) and be the stored span, byte for byte.
The library reader is faked at the module seam; its own guards are tested in the teachings tests.
"""

from __future__ import annotations

import asyncio

import pytest

from app.api import ritual

DAY = "2026-12-07"
# Double space + trailing punctuation: any whitespace normalization would change these bytes.
SPAN = "Peace is not found  by escaping the world, it is lived in the present moment."


def _item(eid: str, **over) -> dict:
    base = {
        "evidence_id": eid,
        "source_url": "https://www.youtube.com/watch?v=abc123",
        "title": "Discourse A",
        "teacher": "Sri Krishnaji",
        "speaker_verified": True,
        "rights_status": "licensed",
        "start_ms": 37_500,
        "end_ms": 50_000,
        "excerpt": SPAN,
    }
    return {**base, **over}


@pytest.fixture
def enforced(monkeypatch):
    ritual._safe_teaching_cache.clear()
    monkeypatch.setattr(ritual, "_canonical_evidence_enforced", lambda items: True)
    monkeypatch.setattr("app.dependencies.get_container_async", _fake_container)
    yield
    ritual._safe_teaching_cache.clear()


async def _fake_container():
    return object()


def _library(monkeypatch, items=None, raises=None, calls=None):
    async def fake(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        if raises:
            raise raises
        return {"items": items or [], "available": True}

    monkeypatch.setattr("app.api.teachings.get_teachings_library", fake)


def _serve(day=DAY):
    return asyncio.run(ritual._safe_teaching_for(day))


def test_enforced_serves_stored_span_byte_identical(enforced, monkeypatch):
    _library(monkeypatch, [_item("ev-1")])
    out = _serve()
    assert out["kind"] == "verbatim_quote"
    assert out["text"] == SPAN and out["text"].encode() == SPAN.encode()
    assert out["evidence_id"] == "ev-1"
    assert out["speaker"] == "Sri Krishnaji"
    assert out["url"].endswith("watch?v=abc123&t=37s")  # timestamp preserved


@pytest.mark.parametrize(
    "bad",
    [
        {"speaker_verified": False},
        {"rights_status": "unverified"},
        {"evidence_id": ""},
        {"excerpt": "Too short."},
        {"start_ms": None},
        {
            "excerpt": "so, this is just a big excuse that we are coming up with that, you know,"
            " this is basically physical movement and all the pleasures of life has basically stopped."
        },
    ],
)
def test_enforced_unqualified_evidence_falls_back_to_practice_prompt(enforced, monkeypatch, bad):
    _library(monkeypatch, [_item("ev-1", **bad)])
    out = _serve()
    assert out["kind"] == "practice_prompt" and "evidence_id" not in out


def test_enforced_empty_governed_pool_falls_back(enforced, monkeypatch):
    _library(monkeypatch, [])
    assert _serve()["kind"] == "practice_prompt"


@pytest.mark.parametrize("exc", [RuntimeError("down"), TimeoutError(), OSError("net")])
def test_enforced_store_error_fails_closed(enforced, monkeypatch, exc):
    _library(monkeypatch, raises=exc)
    assert _serve()["kind"] == "practice_prompt"


def test_enforced_pick_independent_of_store_order(enforced, monkeypatch):
    items = [_item(f"ev-{i}", excerpt=f"{SPAN} Variant {i}.") for i in range(5)]
    _library(monkeypatch, items)
    first = _serve()
    ritual._safe_teaching_cache.clear()
    _library(monkeypatch, list(reversed(items)))
    assert _serve() == first


def test_enforced_result_cached_for_ttl(enforced, monkeypatch):
    calls: list = []
    _library(monkeypatch, [_item("ev-1")], calls=calls)
    _serve()
    _serve()
    assert len(calls) == 1


def test_legacy_posture_never_touches_governed_library(monkeypatch):
    ritual._safe_teaching_cache.clear()
    monkeypatch.setattr(ritual, "_canonical_evidence_enforced", lambda items: False)
    _library(monkeypatch, raises=AssertionError("library must not be read in legacy posture"))
    pool = (
        {
            "text": "A legacy verbatim quote that is long enough.",
            "speaker": "Sri Krishnaji",
            "attribution": "t",
            "source_label": "s",
            "url": "https://www.youtube.com/watch?v=vid1&t=5s",
            "kind": "verbatim_quote",
        },
    )
    monkeypatch.setattr(ritual, "_teaching_pool", lambda: pool)
    monkeypatch.setattr(ritual, "_teaching_for", lambda day: dict(pool[0]))

    async def allow(clips, **_kw):
        return clips

    monkeypatch.setattr(ritual, "filter_current_verbatim_clips", allow)
    try:
        assert _serve()["text"] == pool[0]["text"]
    finally:
        ritual._safe_teaching_cache.clear()
