"""Organization project reads require current membership and never leak scope."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import editorial
from app.dependencies import get_container_async
from services.tenant_context import TenantContext

USER = "11111111-1111-4111-8111-111111111111"
ORG_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ORG_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


class Store:
    def __init__(self):
        self.allowed = {ORG_A}
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        self.org = params["p_organization_id"]
        return self

    def execute(self):
        return SimpleNamespace(
            data=[{"tenant_id": f"org_{self.org}", "permissions": ["editorial.read"]}]
            if self.org in self.allowed
            else []
        )


class Projects:
    status = "unavailable"

    def _project(self):
        return SimpleNamespace(
            project_id=TenantContext.get(),
            title="Title",
            topic="Topic",
            status="review",
            dossier={"secret": "withdrawn dossier excerpt"},
            script=SimpleNamespace(
                script_id="script-1",
                blocks=[SimpleNamespace(block_id="b1", text="script text", secret="hidden")],
            ),
        )

    def list_projects(self):
        return [self._project()]

    def get_project(self, project_id):
        return self._project() if project_id == TenantContext.get() else None

    def project_read_views(self, projects):
        return [
            {
                "id": p.project_id,
                "tenant": TenantContext.get(),
                "script_evidence_status": self.status,
                "dossier": {"text": "withdrawn dossier excerpt"},
                "script": {"text": "script text"},
            }
            for p in projects
        ]


@pytest.fixture
def setup(monkeypatch):
    app = FastAPI()
    user = {"id": USER, "aal": "aal2", "is_superuser": True, "tenant_id": "legacy"}
    app.dependency_overrides[editorial._require_admin] = lambda: user
    app.dependency_overrides[get_container_async] = lambda: object()
    app.include_router(editorial.router)
    store = Store()
    monkeypatch.setattr("services.organization_access.telemetry_db._get_client", lambda: store)
    monkeypatch.setattr(editorial, "get_editorial_service", lambda _: Projects())
    return TestClient(app), store, user


def test_selected_and_legacy_reads_are_isolated(setup):
    client, store, _ = setup
    h = {"X-Organization-ID": ORG_A}
    assert client.get("/api/editorial/projects", headers=h).json()["projects"] == [
        {"project_id": f"org_{ORG_A}", "title": "Title", "topic": "Topic", "status": "review"}
    ]
    assert client.get(f"/api/editorial/projects/org_{ORG_A}", headers=h).status_code == 200
    assert client.get(f"/api/editorial/projects/org_{ORG_A}").status_code == 404
    assert client.get("/api/editorial/projects").json()["projects"][0]["tenant"] == "legacy"
    assert client.get(f"/api/editorial/projects/org_{ORG_B}", headers=h).status_code == 404
    assert store.calls[0][1]["p_user_id"] == USER
    assert client.get("/api/editorial/projects", headers=h).headers["cache-control"] == "no-store"


def test_membership_revocation_invalid_selection_and_unavailable(setup):
    client, store, _ = setup
    assert (
        client.get("/api/editorial/projects", headers={"X-Organization-ID": ORG_B}).status_code
        == 403
    )
    assert (
        client.get("/api/editorial/projects", headers={"X-Organization-ID": "bad"}).status_code
        == 400
    )
    store.allowed.clear()
    assert (
        client.get("/api/editorial/projects", headers={"X-Organization-ID": ORG_A}).status_code
        == 403
    )


def test_legacy_claim_cannot_enter_org_or_use_selected_write(setup):
    client, _, user = setup
    user["tenant_id"] = f"org_{ORG_A}"
    assert client.get("/api/editorial/projects").status_code == 403
    assert (
        client.post(
            "/api/editorial/projects", json={"title": "Title", "topic": "Topic"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/editorial/projects",
            headers={"X-Organization-ID": ORG_A},
            json={"title": "Title", "topic": "Topic"},
        ).status_code
        # Changed deliberately (Lane 5): org project creation is now allowed, but only with
        # editorial.write. This fixture member holds editorial.read only, so it is denied.
        == 403
    )
    assert (
        client.get(
            f"/api/editorial/projects/org_{ORG_A}/dossier/export",
            headers={"X-Organization-ID": ORG_A},
        ).status_code
        == 400
    )


def test_org_payload_minimizes_snapshots_and_blocks_unavailable_scripts(setup):
    client, _, _ = setup
    h = {"X-Organization-ID": ORG_A}
    project_id = f"org_{ORG_A}"
    listing = client.get("/api/editorial/projects", headers=h).json()["projects"][0]
    assert set(listing) == {"project_id", "title", "topic", "status"}
    detail = client.get(f"/api/editorial/projects/{project_id}", headers=h).json()
    assert set(detail) == {
        "project_id",
        "title",
        "topic",
        "status",
        "has_dossier",
        "script_evidence_status",
    }
    assert detail["has_dossier"] is True and detail["script_evidence_status"] == "unavailable"
    assert "withdrawn dossier excerpt" not in str(detail) and "script text" not in str(detail)
    Projects.status = "eligible"
    try:
        detail = client.get(f"/api/editorial/projects/{project_id}", headers=h).json()
        assert detail["script"] == {
            "script_id": "script-1",
            "blocks": [{"block_id": "b1", "text": "script text"}],
        }
        assert "withdrawn dossier excerpt" not in str(detail) and "hidden" not in str(detail)
    finally:
        Projects.status = "unavailable"
    legacy = client.get("/api/editorial/projects/legacy").json()
    assert legacy["dossier"]["text"] == "withdrawn dossier excerpt"
