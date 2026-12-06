from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import editorial
from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import EditorialDossier, EditorialProject
from services.editorial.research_export import export_research_dossier


def evidence():
    return EvidenceCandidate(
        evidence_id="e",
        source_id="s",
        source_url="https://example.com/source",
        source_title="Source",
        source_version="1",
        content_hash="hash",
        text="Teaching",
        retrieval_source="fixture",
    )


def dossier():
    return EditorialDossier(
        dossier_id="d", topic="attention", evidence_items=[evidence()], clip_recommendations=[]
    )


def test_export_uses_current_evidence_and_allowlist():
    item = evidence()
    result = export_research_dossier(dossier(), lambda ids: {"e": item})
    assert result["evidence"][0]["source_url"] == item.source_url
    assert "provenance" not in result["evidence"][0]
    assert "text" not in result["evidence"][0]
    assert "objective" not in result
    assert "reviewer_id" not in str(result)


@pytest.mark.parametrize("current", [{}, {"e": evidence().model_copy(update={"text": "changed"})}])
def test_export_refuses_withdrawn_or_changed_evidence(current):
    with pytest.raises(ValueError):
        export_research_dossier(dossier(), lambda ids: current)


def test_export_refuses_incomplete_dossier():
    with pytest.raises(ValueError):
        export_research_dossier(
            dossier().model_copy(update={"lane_errors": ["unavailable"]}), Mock()
        )


def test_export_route_denies_foreign_project_and_sets_private_headers(monkeypatch):
    service = Mock()
    service.get_project.return_value = None
    monkeypatch.setattr(editorial, "get_editorial_service", lambda _: service)
    app = FastAPI()
    app.include_router(editorial.router)
    app.dependency_overrides[editorial._editorial_admin] = lambda: {
        "id": "admin",
        "tenant_id": "foreign",
    }
    app.dependency_overrides[editorial.get_container_async] = lambda: object()
    client = TestClient(app)
    assert client.get("/api/editorial/projects/p/dossier/export").status_code == 404
    service.get_project.return_value = EditorialProject(
        project_id="p", tenant_id="foreign", title="T", topic="T", dossier=dossier()
    )
    service._evidence_resolver = lambda ids: {"e": evidence()}
    response = client.get("/api/editorial/projects/p/dossier/export")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
