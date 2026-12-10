"""Audit 2026-12-10 (spec 9 / 26.6): revisions, production export, inclusion reasons, demand wiring."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.api import editorial as editorial_api
from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import (
    EditorialApprovalError,
    EditorialIntelligenceService,
    ScriptBlock,
)
from services.editorial.editorial_store import SupabaseEditorialStore
from tests.test_editorial_persistence_and_approval_2026_11_26 import FakeClient

QUOTE = "Suffering is born from division within oneself."


def _ev(text: str = QUOTE) -> EvidenceCandidate:
    return EvidenceCandidate(
        evidence_id="ev-1",
        source_id="src-1",
        source_title="T",
        source_url="https://www.youtube.com/watch?v=xyz98765432",
        source_type="video",
        teacher_id="preethaji",
        speaker_verified=True,
        text=text,
        start_time=30.0,
        end_time=45.0,
        retrieval_source="qdrant",
        rights_status="licensed",
        concepts=["Suffering State"],
        retrieval_lanes=["qdrant"],
    )


def _svc(store: Any = None, evidence: dict[str, EvidenceCandidate] | None = None):
    current = evidence if evidence is not None else {"ev-1": _ev()}
    svc = EditorialIntelligenceService(
        search_fn=lambda t, s, n: [_ev()],
        evidence_resolver=lambda ids: {i: current[i] for i in ids if i in current},
        store=store,
    )
    return svc, current


def _blocks(extra: str = "") -> list[ScriptBlock]:
    return [
        ScriptBlock(
            block_id="b1",
            block_type="exact_quote",
            text=QUOTE,
            teacher_attributed="preethaji",
            evidence_ids=["ev-1"],
        ),
        ScriptBlock(block_id="b2", block_type="editorial_narration", text="Intro" + extra),
    ]


def test_every_script_revision_is_persisted_and_survives_restart() -> None:
    client = FakeClient()
    svc, _ = _svc(SupabaseEditorialStore(client))
    p = svc.create_project(title="Title", topic="S", author_id="alice")
    svc.attach_script_revision(
        p.project_id, title="D1", topic="S", blocks=_blocks(), actor_id="alice"
    )
    svc.attach_script_revision(
        p.project_id, title="D2", topic="S", blocks=_blocks(" v2"), actor_id="alice"
    )
    restored, _ = _svc(SupabaseEditorialStore(client))
    loaded = restored.get_project(p.project_id)
    assert loaded is not None and loaded.script is not None
    assert [r.title for r in loaded.script_revisions] == ["D1", "D2"]


def _approved(svc: EditorialIntelligenceService):
    p = svc.create_project(title="Title", topic="S", author_id="alice")
    p = svc.attach_script_revision(
        p.project_id, title="D", topic="S", blocks=_blocks(), actor_id="alice"
    )
    return svc.approve_project(
        p.project_id, reviewer_id="bob", expected_script_id=p.script.script_id
    )


def test_export_requires_approval() -> None:
    svc, _ = _svc()
    p = svc.create_project(title="Title", topic="S", author_id="alice")
    p = svc.attach_script_revision(
        p.project_id, title="D", topic="S", blocks=_blocks(), actor_id="alice"
    )
    with pytest.raises(EditorialApprovalError):
        svc.export_approved_script(p.project_id)


def test_export_contains_blocks_citations_and_reviewer_and_rechecks_evidence() -> None:
    svc, current = _svc()
    p = _approved(svc)
    out = svc.export_approved_script(p.project_id)
    assert out["format"] == "editorial-script-v1"
    assert out["approved_by"] == "bob" and out["script_id"] == p.script.script_id
    assert [b["block_id"] for b in out["blocks"]] == ["b1", "b2"]
    assert out["citations"][0]["evidence_id"] == "ev-1"
    current["ev-1"] = _ev("Different canonical words now.")
    with pytest.raises(EditorialApprovalError):
        svc.export_approved_script(p.project_id)


def test_dossier_clip_states_why_it_was_included() -> None:
    svc, _ = _svc()
    clip = svc.generate_dossier(topic="suffering").clip_recommendations[0]
    assert "qdrant" in clip.inclusion_reason and "preethaji" in clip.inclusion_reason


def test_service_wires_seeker_demand_from_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def clusters() -> list[dict[str, Any]]:
        return [{"cluster_label": "Anger", "size": 7}]

    monkeypatch.setattr(editorial_api.telemetry_db, "get_topic_clusters", clusters)
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)
    container = SimpleNamespace(telemetry_sink=SimpleNamespace(client=FakeClient()))
    try:
        svc = editorial_api.get_editorial_service(container)  # type: ignore[arg-type]
        assert svc._seeker_demand_fn is not None
        rows = svc._seeker_demand_fn()
        assert rows[0]["topic"] == "Anger" and rows[0]["query_count"] == 7
        # Telemetry has no per-topic abstain signal: it must be unknown, not a fabricated 0.0.
        assert rows[0]["abstain_rate"] is None
    finally:
        monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)
