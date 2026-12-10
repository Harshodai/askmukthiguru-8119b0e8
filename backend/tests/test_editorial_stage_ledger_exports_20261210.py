"""Audit 2026-12-10 pass 2 (spec 9 / 26.6): stage set, ledger RPC, approver scope, exports."""

from __future__ import annotations

import csv
import io
import typing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import telemetry_db
from app.api import editorial as editorial_api
from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import (
    EditorialApprovalError,
    EditorialIntelligenceService,
    EditorialStage,
    ScriptBlock,
)

QUOTE = "Suffering is born from division within oneself."
MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
STAGES = [
    "idea", "research", "evidence_collection", "coverage_analysis", "editorial_frame",
    "brief", "teaching_sequence", "outline", "script", "fact_check", "review", "approved",
    "production", "published", "feedback", "archived",
]  # fmt: skip


def _ev(i: int = 1, text: str = QUOTE, concepts: list[str] | None = None) -> EvidenceCandidate:
    return EvidenceCandidate(
        evidence_id=f"ev-{i}",
        source_id=f"src-{i}",
        source_title="Talk",
        source_url="https://www.youtube.com/watch?v=xyz98765432",
        source_type="video",
        teacher_id="preethaji",
        speaker_verified=True,
        text=text,
        start_time=30.0,
        end_time=45.0,
        retrieval_source="qdrant",
        retrieval_score=0.8 if i == 1 else None,
        rights_status="licensed",
        concepts=concepts if concepts is not None else ["Suffering State"],
    )


def _svc(evidence: list[EvidenceCandidate] | None = None) -> EditorialIntelligenceService:
    items = evidence or [_ev()]
    by_id = {e.evidence_id: e for e in items}
    return EditorialIntelligenceService(
        search_fn=lambda t, s, n: items,
        evidence_resolver=lambda ids: {i: by_id[i] for i in ids if i in by_id},
    )


def _blocks() -> list[ScriptBlock]:
    return [
        ScriptBlock(block_id="b1", block_type="exact_quote", text=QUOTE,
                    teacher_attributed="preethaji", evidence_ids=["ev-1"]),
        ScriptBlock(block_id="b2", block_type="ai_explanation", text="=cmd|' /C calc'!A0"),
    ]  # fmt: skip


def _approved(svc: EditorialIntelligenceService):
    p = svc.create_project(title="Title", topic="S", author_id="alice")
    p = svc.attach_script_revision(
        p.project_id, title="D", topic="S", blocks=_blocks(), actor_id="alice"
    )
    return svc.approve_project(
        p.project_id, reviewer_id="bob", expected_script_id=p.script.script_id
    )


def test_stage_set_is_the_full_spec_9_1_workflow() -> None:
    assert list(typing.get_args(EditorialStage)) == STAGES


def test_migration_widens_status_and_writes_revision_and_approval_ledgers() -> None:
    files = sorted(MIGRATIONS.glob("2026121020*_editorial*.sql"))
    assert len(files) == 1
    sql = files[0].read_text()
    assert sql.startswith("-- REVERT:")
    assert "DROP CONSTRAINT IF EXISTS editorial_projects_status_check" in sql
    assert all(f"'{s}'" in sql for s in STAGES)
    assert "CREATE OR REPLACE FUNCTION public.commit_editorial_project" in sql
    assert "INSERT INTO public.editorial_scripts" in sql
    assert "INSERT INTO public.editorial_approvals" in sql
    assert "GRANT SELECT, INSERT ON public.editorial_scripts" in sql
    assert "'production'" in sql and "Active evidence changed" in sql


def test_illegal_stage_jumps_are_refused() -> None:
    svc = _svc()
    p = svc.create_project(title="Title", topic="S", author_id="alice")
    for target in ("approved", "published", "review", "production", "feedback"):
        with pytest.raises(EditorialApprovalError):
            svc.advance_stage(p.project_id, target, actor_id="alice")
    svc.advance_stage(p.project_id, "editorial_frame", actor_id="alice")
    with pytest.raises(EditorialApprovalError):  # no going back to an earlier planning stage
        svc.advance_stage(p.project_id, "coverage_analysis", actor_id="alice")


def test_production_feedback_and_archive_follow_approval_and_publication() -> None:
    svc = _svc()
    p = _approved(svc)
    with pytest.raises(EditorialApprovalError):
        svc.advance_stage(p.project_id, "feedback", actor_id="bob")
    assert svc.advance_stage(p.project_id, "production", actor_id="bob").status == "production"
    assert svc.publish_project(p.project_id, publisher_id="bob").status == "published"
    done = svc.advance_stage(p.project_id, "feedback", actor_id="bob", notes="12k views")
    assert done.status == "feedback" and done.audit_log[-1]["notes"] == "12k views"
    svc.advance_stage(p.project_id, "archived", actor_id="bob")
    with pytest.raises(EditorialApprovalError):
        svc.attach_brief(p.project_id, svc.generate_brief(dossier=svc.generate_dossier(topic="S")))


def test_production_blocked_when_evidence_changed() -> None:
    items = [_ev()]
    svc = EditorialIntelligenceService(
        search_fn=lambda t, s, n: items,
        evidence_resolver=lambda ids: {e.evidence_id: e for e in items if e.evidence_id in ids},
    )
    p = _approved(svc)
    items[0] = _ev(text="Different words now.")
    with pytest.raises(EditorialApprovalError):
        svc.advance_stage(p.project_id, "production", actor_id="bob")


def test_approve_route_stays_legacy_admin_only() -> None:
    # Organization projects have no approver-role model yet, so approval keeps the legacy
    # admin guard (an X-Organization-ID request gets 400; see test_research_workspace_api).
    route = next(
        r for r in editorial_api.router.routes if r.path.endswith("/projects/{project_id}/approve")
    )
    calls = [d.call for d in route.dependant.dependencies]
    assert editorial_api._editorial_admin in calls


def test_dossier_exposes_repeated_concepts_and_real_per_source_confidence() -> None:
    items = [_ev(1, concepts=["A", "B"]), _ev(2, text="Other.", concepts=["A"])]
    d = _svc(items).generate_dossier(topic="t")
    assert d.repeated_concepts == [{"concept": "A", "count": 2}]
    first, second = d.clip_recommendations
    assert first.retrieval_score == 0.8 and first.speaker_verified is True
    assert second.retrieval_score is None and second.rerank_score is None  # explicit null


def test_opportunities_report_surfaces_unavailable_demand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: None)
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)
    try:
        svc = editorial_api.get_editorial_service(SimpleNamespace(telemetry_sink=None))  # type: ignore[arg-type]
        report = svc.discover_opportunities_report()
    finally:
        monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)
    assert report["opportunities"] == [] and report["demand_status"] == "unavailable"
    assert _svc().discover_opportunities_report()["demand_status"] == "not_configured"


def test_teleprompter_and_shot_list_exports_carry_timestamps_and_labels() -> None:
    from services.editorial.script_export import render_shot_list_csv, render_teleprompter

    svc = _svc()
    exported = svc.export_approved_script(_approved(svc).project_id)
    text = render_teleprompter(exported)
    assert QUOTE in text and "preethaji" in text and "00:30" in text
    assert "AI EXPLANATION" in text  # never presented as a teacher's words
    rows = list(csv.DictReader(io.StringIO(render_shot_list_csv(exported))))
    assert rows[0]["start_time"] == "30.0" and rows[0]["end_time"] == "45.0"
    assert rows[1]["text"].startswith("'=")  # spreadsheet formula injection neutralised


def test_teaching_sequence_recommendation_explains_each_step() -> None:
    svc = _svc([_ev(1, text="I feel stuck and suffer.", concepts=[]),
                _ev(2, text="Sit quietly and begin this meditation practice today.", concepts=[])])  # fmt: skip
    p = svc.create_project(title="Title", topic="S", author_id="alice")
    p = svc.attach_dossier(p.project_id, svc.generate_dossier(topic="S"), actor_id="alice")
    p = svc.attach_teaching_sequence(p.project_id, actor_id="alice")
    assert p.status == "teaching_sequence"
    assert [s.evidence_id for s in p.teaching_sequence] == ["ev-1", "ev-2"]
    assert all(s.why for s in p.teaching_sequence)


# --- route wiring: the features above must be reachable over HTTP -----------------------------


class _StubSvc:
    def discover_opportunities_report(self, *, limit: int) -> dict[str, Any]:
        return {"opportunities": [], "demand_status": "unavailable", "demand_note": "x"}

    def export_approved_script(self, project_id: str) -> dict[str, Any]:
        return {
            "script_id": "s", "title": "T", "approved_by": "bob",
            "blocks": [{"block_id": "b1", "block_type": "editorial_narration", "text": "Hello",
                        "teacher_attributed": None, "evidence_ids": []}],
            "citations": [],
        }  # fmt: skip


def _with_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", _StubSvc())


def test_opportunities_route_returns_demand_status(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    _with_stub(monkeypatch)
    out = asyncio.run(
        editorial_api.discover_content_opportunities(limit=3, _admin={}, container=None)  # type: ignore[arg-type]
    )
    assert out["demand_status"] == "unavailable"


@pytest.mark.parametrize(
    ("fmt", "media", "needle"),
    [("teleprompter", "text/plain", "Hello"), ("shotlist_csv", "text/csv", "block_id"),
     ("shotlist_json", "application/json", "b1")],
)  # fmt: skip
def test_script_export_route_supports_production_formats(
    monkeypatch: pytest.MonkeyPatch, fmt: str, media: str, needle: str
) -> None:
    import asyncio

    _with_stub(monkeypatch)
    resp = asyncio.run(
        editorial_api.export_project_script("p", format=fmt, _admin={}, container=None)  # type: ignore[arg-type]
    )
    assert resp.media_type.startswith(media) and needle in resp.body.decode()
    assert resp.headers["cache-control"] == "private, no-store"


def test_stage_and_teaching_sequence_routes_exist() -> None:
    paths = {getattr(r, "path", None) for r in editorial_api.router.routes}
    assert "/api/editorial/projects/{project_id}/stage" in paths
    assert "/api/editorial/projects/{project_id}/teaching-sequence" in paths
