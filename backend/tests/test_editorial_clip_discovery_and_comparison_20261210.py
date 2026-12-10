"""V1 question->clip discovery and ED-12 book/video comparison + evolution (2026-12-10).

Fakes only: no LLM, no live store. Pins that governed text is returned unmodified, that
unlicensed/unresolvable evidence is excluded, and that absent date data is reported, not guessed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import editorial as editorial_api
from app.api.admin import _require_admin
from app.dependencies import get_container_async
from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import EditorialIntelligenceService
from services.evidence_governance import EvidenceGovernanceUnavailable

TEXT = "  Fear dissolves when you  stay with it.\n"  # odd spacing must survive untouched


def _ev(eid, *, st="video", text=TEXT, concepts=(), prov=None, **kw):
    base = dict(
        evidence_id=eid,
        source_id=f"src-{eid}",
        source_type=st,
        source_title=f"title-{eid}",
        source_url=f"https://y/{eid}",
        teacher_id="krishnaji",
        speaker_verified=True,
        text=text,
        start_time=10.0,
        end_time=20.0,
        retrieval_source="qdrant",
        retrieval_score=0.7,
        rerank_score=0.9,
        rights_status="licensed",
        concepts=list(concepts),
        provenance=prov or {},
    )
    base.update(kw)
    return EvidenceCandidate(**base)


def _svc(items, resolver="same"):
    if resolver == "same":
        resolver = lambda ids: {i.evidence_id: i for i in items if i.evidence_id in ids}  # noqa: E731
    return EditorialIntelligenceService(
        search_fn=lambda topic, scope, limit: list(items), evidence_resolver=resolver
    )


def test_discovery_returns_required_fields_verbatim_with_playback_pad():
    out = _svc([_ev("a", concepts=["fear"])]).discover_clips(question="how to handle fear")
    clip = out["clips"][0]
    assert clip["verbatim_text"] == TEXT  # byte-exact, never stripped or cleaned
    assert (clip["start_ms"], clip["end_ms"]) == (10_000, 20_000)
    assert (clip["playback_start_ms"], clip["playback_end_ms"]) == (9_750, 20_250)
    for k in (
        "evidence_id",
        "source_id",
        "source_url",
        "teacher_id",
        "speaker_verified",
        "rights_status",
        "retrieval_score",
        "rerank_score",
        "concepts",
    ):
        assert k in clip
    assert clip["speaker_verified"] is True and clip["rights_status"] == "licensed"
    # fields that do not exist on stored clips are null with a stated reason
    assert clip["speaker_evidence_ref"] is None and out["null_reasons"]["speaker_evidence_ref"]
    assert out["null_reasons"]["relevance_explanation"]
    assert out["evidence_ids"] == ["a"]  # feedable straight into sequence-plan


def test_discovery_excludes_unlicensed_and_flags_unverified_speaker():
    items = [
        _ev("ok"),
        _ev("lic", rights_status="unverified"),
        _ev("spk", speaker_verified=False),
    ]
    svc = _svc(
        items,
        resolver=lambda ids: {i.evidence_id: i for i in items if i.rights_status == "licensed"},
    )
    out = svc.discover_clips(question="q")
    ids = [c["evidence_id"] for c in out["clips"]]
    assert "lic" not in ids and ids == ["ok", "spk"]
    assert {e["evidence_id"]: e["reason"] for e in out["excluded"]} == {
        "lic": "not_resolvable_or_not_licensed"
    }
    flagged = {c["evidence_id"]: c["eligible_for_sequence"] for c in out["clips"]}
    assert flagged == {"ok": True, "spk": False}
    assert out["evidence_ids"] == ["ok"]


def test_discovery_start_pad_floors_at_zero():
    out = _svc([_ev("a", start_time=0.1)]).discover_clips(question="q")
    assert out["clips"][0]["playback_start_ms"] == 0


def test_discovery_without_resolver_or_with_unavailable_store_raises():
    with pytest.raises(EvidenceGovernanceUnavailable):
        _svc([_ev("a")], resolver=None).discover_clips(question="q")

    def boom(ids):
        raise EvidenceGovernanceUnavailable("down")

    with pytest.raises(EvidenceGovernanceUnavailable):
        _svc([_ev("a")], resolver=boom).discover_clips(question="q")


def _client(svc, monkeypatch):
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", svc)
    app = FastAPI()
    app.include_router(editorial_api.router)
    app.dependency_overrides[_require_admin] = lambda: {
        "id": "admin-1",
        "aal": "aal2",
        "is_superuser": True,
    }
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace()
    return TestClient(app, raise_server_exceptions=False)


def test_discovery_route_no_store_and_503_when_store_down(monkeypatch):
    ok = _client(_svc([_ev("a")]), monkeypatch).post(
        "/api/editorial/clip-discovery", json={"question": "fear"}
    )
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "private, no-store"
    assert ok.json()["clips"][0]["verbatim_text"] == TEXT

    def boom(ids):
        raise EvidenceGovernanceUnavailable("down")

    down = _client(_svc([_ev("a")], resolver=boom), monkeypatch).post(
        "/api/editorial/clip-discovery", json={"question": "fear"}
    )
    assert down.status_code == 503


# ---- ED-12 -----------------------------------------------------------------------------------


def test_compare_pairs_by_concept_tag_without_prose():
    items = [
        _ev("v1", concepts=["fear", "presence"]),
        _ev("b1", st="book", concepts=["fear", "karma"], teacher_id="preethaji"),
    ]
    out = _svc(items).compare_book_and_video("fear")
    assert out["agreement"] == ["fear"]
    assert out["only_in_book"] == ["karma"] and out["only_in_video"] == ["presence"]
    fear = next(c for c in out["concepts"] if c["concept"] == "fear")
    assert fear["book"][0]["verbatim_text"] == TEXT and fear["video"][0]["evidence_id"] == "v1"
    assert fear["book"][0]["teacher_id"] == "preethaji"
    assert out["agreement_basis"] == "shared_concept_tag_only"


def test_evolution_orders_by_real_date_and_lists_undated_separately():
    items = [
        _ev("late", prov={"published_at": "2024-05-01"}),
        _ev("early", prov={"upload_date": "20200102"}),
        _ev("none"),
    ]
    out = _svc(items).teaching_evolution("fear")
    assert [i["evidence_id"] for i in out["dated"]] == ["early", "late"]
    assert out["dated"][0]["date_field"] == "upload_date"
    assert [i["evidence_id"] for i in out["undated"]] == ["none"]
    assert out["field_unavailable"] is None


def test_evolution_reports_field_unavailable_when_no_item_has_a_date():
    out = _svc([_ev("a"), _ev("b", prov={"corpus_version": "v13"})]).teaching_evolution("x")
    assert out["dated"] == [] and len(out["undated"]) == 2
    assert out["field_unavailable"]["reason"]  # explicit, never guessed from release version


def test_comparison_and_evolution_routes_are_wired(monkeypatch):
    c = _client(_svc([_ev("a", concepts=["fear"])]), monkeypatch)
    for path in ("book-video-comparison", "teaching-evolution"):
        r = c.get(f"/api/editorial/{path}", params={"topic": "fear"})
        assert r.status_code == 200, path
        assert r.headers["cache-control"] == "private, no-store"
