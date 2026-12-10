"""Spec 12.1/12.2/12.4: server-side sequence preview with explicit nulls (2026-12-10)."""

from services.video_composition import build_sequence_preview

REQUIRED = {
    "evidence_id",
    "source_id",
    "source_url",
    "start_ms",
    "end_ms",
    "excerpt",
    "teacher_id",
    "rights_status",
    "speaker_verified",
    "speaker_evidence_ref",
    "pedagogical_role",
    "why",
    "relevance_explanation",
    "related_concepts",
    "prerequisites",
}


def _c(eid, text, s=0, e=10_000, **kw):
    base = {
        "evidence_id": eid,
        "source_id": "v1",
        "source_url": "https://y/v1",
        "text": text,
        "start_time": s / 1000,
        "end_time": e / 1000,
        "teacher_id": "krishnaji",
        "speaker_verified": True,
        "rights_status": "licensed",
        "provenance": {"speaker_evidence_ref": "ref-1"},
    }
    base.update(kw)
    return base


def test_preview_orders_explains_and_nulls_missing_fields_with_reason():
    out = build_sequence_preview(
        [
            _c("p", "Close your eyes and breathe."),
            _c("o", "Anxiety and fear are a struggle."),
        ]
    )
    assert [i["evidence_id"] for i in out["sequence"]] == ["o", "p"]
    item = out["sequence"][0]
    assert REQUIRED <= set(item)
    assert item["related_concepts"] is None and out["null_reasons"]["related_concepts"]
    assert item["speaker_evidence_ref"] == "ref-1"
    assert item["excerpt"] == "Anxiety and fear are a struggle."  # verbatim, untouched


def test_preview_never_admits_unverified_or_unlicensed_and_reports_why():
    out = build_sequence_preview(
        [
            _c("a", "Be still.", speaker_verified=False),
            _c("b", "Be calm.", rights_status="unverified"),
            _c("c", "Be here."),
        ]
    )
    assert [i["evidence_id"] for i in out["sequence"]] == ["c"]
    assert {d["evidence_id"]: d["reason"] for d in out["dropped"]} == {
        "a": "speaker_unverified",
        "b": "rights_not_licensed",
    }
    assert out["single_clip_suffices"] is True


def test_preview_duration_budget_exclude_and_reorder_cannot_add():
    cands = [
        _c("o", "Fear and pain.", 0, 30_000),
        _c("i", "We realize the truth.", 0, 30_000),
        _c("p", "Close your eyes.", 0, 30_000),
    ]
    out = build_sequence_preview(cands, max_duration_ms=65_000)
    assert [d["reason"] for d in out["dropped"]] == ["over_duration_budget"]
    out = build_sequence_preview(cands, exclude=["o"], order_override=["p", "i", "zzz"])
    assert [i["evidence_id"] for i in out["sequence"]] == ["p", "i"]  # 'zzz' ignored


def test_sequence_plan_route_is_wired():
    from app.api.editorial import router

    paths = {(m, r.path) for r in router.routes for m in getattr(r, "methods", [])}
    assert ("POST", "/api/editorial/projects/{project_id}/sequence-plan") in paths
