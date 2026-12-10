"""Editorial fact-check verifies against server-fetched evidence, never client-supplied text."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import app.api.editorial as editorial_api
import services.evidence_adapters.qdrant_adapter as qa
from domain.evidence_contract import ClaimVerificationReport, EvidenceCandidate
from services.editorial.editorial_service import EditorialIntelligenceService, ScriptBlock
from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from services.evidence_governance import EvidenceGovernanceUnavailable
from services.guru_registry import get_gurus

TEXT = "Be still and know."
T1 = get_gurus()[0].id
T2 = get_gurus()[1].id


def _ev(
    eid: str = "e1", text: str = TEXT, teacher: str = T1, verified: bool = True
) -> EvidenceCandidate:
    return EvidenceCandidate(
        evidence_id=eid,
        source_id="s1",
        text=text,
        teacher_id=teacher,
        speaker_verified=verified,
        retrieval_source="qdrant",
    )


def _svc(store: dict[str, EvidenceCandidate]) -> EditorialIntelligenceService:
    return EditorialIntelligenceService(
        search_fn=lambda *_: [],
        evidence_resolver=lambda ids: {i: store[i] for i in ids if i in store},
    )


def _quote(ids: list[str], teacher: str | None = T1, text: str = TEXT) -> ScriptBlock:
    return ScriptBlock(
        block_id="b1",
        block_type="exact_quote",
        text=text,
        teacher_attributed=teacher,
        evidence_ids=ids,
    )


def _status(report: ClaimVerificationReport) -> str:
    return report.mappings[0].verification_status


def test_matching_server_id_verifies() -> None:
    assert _status(_svc({"e1": _ev()}).fact_check_blocks([_quote(["e1"])])) == "verified"


def test_fabricated_client_evidence_is_not_verified() -> None:
    r = _svc({}).fact_check_blocks([_quote(["fake"], text="Invented words.")])
    assert _status(r) == "unverifiable"
    assert not r.passed


def test_unknown_id_is_unverifiable() -> None:
    r = _svc({"e1": _ev()}).fact_check_blocks([_quote(["nope"])])
    assert _status(r) == "unverifiable"


def test_altered_claim_text_against_server_record_is_rejected() -> None:
    r = _svc({"e1": _ev()}).fact_check_blocks(
        [_quote(["e1"], text="Something the teacher never said.")]
    )
    assert _status(r) == "quote_mismatch"
    assert not r.passed


def test_unverified_speaker_on_server_record_blocks_exact_quote() -> None:
    r = _svc({"e1": _ev(verified=False)}).fact_check_blocks([_quote(["e1"])])
    assert _status(r) == "quote_mismatch"


def test_exact_quote_without_teacher_not_verified() -> None:
    svc = _svc({"e1": _ev()})
    for teacher in (None, ""):
        r = svc.fact_check_blocks([_quote(["e1"], teacher=teacher)])
        assert _status(r) != "verified"
        assert "attributed teacher" in r.mappings[0].notes
        assert not r.passed


def test_misattribution_still_caught() -> None:
    r = _svc({"e1": _ev(teacher=T1)}).fact_check_blocks([_quote(["e1"], teacher=T2)])
    assert _status(r) == "misattributed"


# --- resolver, adapter and API-level checks ---

SPAN_UUID = "11111111-1111-1111-1111-111111111111"


def _pt(pid: str, payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(id=pid, payload=payload, score=0.0)


def _payload(**kw: Any) -> dict[str, Any]:
    base = {
        "verbatim_text": TEXT,
        "source_url": "https://example.test/v",
        "video_id": "vid",
        "domain_rights_status": "licensed",
        "guru_id": T1,
        "speaker_verified": True,
    }
    return {**base, **kw}


class _FakeQdrant:
    def __init__(self, by_key: dict[str, list[SimpleNamespace]], by_id: list[SimpleNamespace]):
        self.by_key, self.by_id = by_key, by_id

    def scroll(self, *, scroll_filter: Any, **_: Any) -> tuple[list[SimpleNamespace], None]:
        return self.by_key.get(scroll_filter.must[0].key, []), None

    def retrieve(self, *, ids: list[str], **_: Any) -> list[SimpleNamespace]:
        return [p for p in self.by_id if p.id in ids]


def test_fetch_by_ids_maps_ids_and_enforces_licensing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        qa, "source_is_authoritatively_licensed", lambda **kw: kw["source_id"] != "bad"
    )
    client = _FakeQdrant(
        {
            "source_span_id": [_pt("p1", _payload(source_span_id="span-1"))],
            "evidence_id": [_pt("p2", _payload(evidence_id="ev-2"))],
        },
        [
            _pt(SPAN_UUID, _payload()),
            _pt("p9", _payload(source_asset_id="bad", source_span_id="span-bad")),
        ],
    )
    out = QdrantEvidenceAdapter(client, "col").fetch_by_ids(
        ["span-1", "ev-2", SPAN_UUID, "span-bad"]
    )
    assert {"span-1", "ev-2", SPAN_UUID} <= set(out)
    assert "span-bad" not in out
    assert out["span-1"].speaker_verified is True and out["span-1"].text == TEXT


def _container(client: Any) -> Any:
    return SimpleNamespace(embedding=None, memgraph_driver=None, qdrant_client=client)


@pytest.fixture
def _fresh_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)


def test_registry_unavailable_gives_503(
    _fresh_singleton: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    async def unavailable(_: list[str]) -> dict[str, EvidenceCandidate]:
        raise EvidenceGovernanceUnavailable("Registry unavailable")

    monkeypatch.setattr(editorial_api, "resolve_active_candidates", unavailable)
    app = FastAPI()
    app.include_router(editorial_api.router)
    app.dependency_overrides[editorial_api._require_admin] = lambda: {"sub": "editor"}
    app.dependency_overrides[editorial_api.get_container_async] = lambda: _container(None)
    response = TestClient(app).post(
        "/api/editorial/fact-check", json={"blocks": [_quote(["e1"]).model_dump()]}
    )
    assert response.status_code == 503


def test_api_rejects_client_evidence_pool_and_verifies_ids_only(
    _fresh_singleton: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    async def resolve(ids: list[str]) -> dict[str, EvidenceCandidate]:
        assert ids == ["e1"]
        return {
            "e1": _ev().model_copy(
                update={"retrieval_source": "canonical", "rights_status": "licensed"}
            )
        }

    monkeypatch.setattr(editorial_api, "resolve_active_candidates", resolve)
    altered = "Altered words the teacher never said."

    app = FastAPI()
    app.include_router(editorial_api.router)
    app.dependency_overrides[editorial_api._require_admin] = lambda: {"sub": "editor"}
    app.dependency_overrides[editorial_api.get_container_async] = lambda: _container(None)
    client = TestClient(app)

    forged_resp = client.post(
        "/api/editorial/fact-check",
        json={
            "blocks": [_quote(["e1"], text=altered).model_dump()],
            "evidence_pool": [_ev("e1", text=altered).model_dump()],
        },
    )
    assert forged_resp.status_code == 422

    attach_forged = client.post(
        "/api/editorial/projects/proj-1/script",
        json={
            "title": "Title",
            "topic": "Stillness",
            "blocks": [_quote(["e1"], text=altered).model_dump()],
            "evidence_pool": [_ev("e1", text=altered).model_dump()],
        },
    )
    assert attach_forged.status_code == 422

    req = editorial_api.FactCheckRequest(blocks=[_quote(["e1"], text=altered)])
    out = asyncio.run(editorial_api.fact_check_script(req, _admin={}, container=_container(None)))
    assert out["passed"] is False
    assert out["mappings"][0]["verification_status"] == "quote_mismatch"
    assert out["evidence_pool_trust"] == "server"


def test_quote_and_teacher_must_match_same_canonical_span() -> None:
    named = _ev("teacher", text="Other words.").model_copy(update={"surrounding_context": TEXT})
    quote = _ev("quote", teacher=T2)
    svc = _svc({"teacher": named, "quote": quote})
    result = svc.fact_check_blocks([_quote(["teacher", "quote"])])
    assert _status(result) == "quote_mismatch"


def test_revocation_blocks_approval_and_publication() -> None:
    from services.editorial.editorial_service import EditorialApprovalError

    records = {"e1": _ev()}
    service = _svc(records)
    project = service.create_project(title="Title", topic="Stillness", author_id="author")
    script = service.build_verified_script(
        title="Title", topic="Stillness", blocks=[_quote(["e1"])]
    )
    service.attach_script(project.project_id, script, actor_id="author")
    records.clear()
    with pytest.raises(EditorialApprovalError, match="changed since attachment"):
        service.approve_project(project.project_id, reviewer_id="reviewer")
    records["e1"] = _ev()
    service.approve_project(project.project_id, reviewer_id="reviewer")
    records.clear()
    with pytest.raises(EditorialApprovalError, match="changed after approval"):
        service.publish_project(project.project_id, publisher_id="reviewer")
    assert service.get_project(project.project_id).status == "approved"


def test_opportunities_do_not_read_private_queries(_fresh_singleton: None) -> None:
    class NoTelemetryReads:
        def table(self, name: str) -> None:
            pytest.fail(f"Unexpected telemetry query: {name}")

    container = SimpleNamespace(telemetry_sink=SimpleNamespace(client=NoTelemetryReads()))
    result = asyncio.run(
        editorial_api.discover_content_opportunities(_admin={}, container=container)
    )
    # demand_status/demand_note were added so an empty list is never read as "no demand".
    assert result["opportunities"] == []


@pytest.mark.parametrize("has_licensed_book", [False, True])
def test_editorial_ingestion_status_reports_governed_books_dynamically(
    _fresh_singleton: None, monkeypatch: pytest.MonkeyPatch, has_licensed_book: bool
) -> None:
    from app import telemetry_db
    from services.evidence_governance import EvidenceGovernanceStore

    class _Query:
        def select(self, *_a):
            return self

        def eq(self, *_a):
            return self

        def order(self, *_a):
            return self

        def range(self, *_a):
            return self

        def execute(self):
            return SimpleNamespace(data=[{"evidence_id": "book-ev-1"}] if has_licensed_book else [])

    class _BookClient:
        def table(self, name: str):
            assert name == "canonical_evidence"
            return _Query()

    monkeypatch.setattr(telemetry_db, "_get_client", lambda: _BookClient())
    licensed_book = _ev("book-ev-1").model_copy(update={"rights_status": "licensed"})
    monkeypatch.setattr(
        EvidenceGovernanceStore,
        "resolve",
        lambda self, ids, **_k: {"book-ev-1": licensed_book} if has_licensed_book else {},
    )
    svc = editorial_api.get_editorial_service(_container(None))
    status = svc._ingestion_status_fn()
    assert status == {
        "book_registration": "present" if has_licensed_book else "none",
        "book_projection": "unknown",
    }
