from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient

from app.api import learning_paths as api
from domain.evidence_contract import EvidenceCandidate


class Store:
    revisions = {}
    reviews = {}

    def __init__(self, client):
        pass

    def create(self, row):
        self.revisions[(row["tenant_id"], row["revision_id"])] = row
        return row

    def revision(self, tenant, revision_id):
        return self.revisions.get((tenant, revision_id))

    def decision(self, tenant, revision_id):
        return self.reviews.get((tenant, revision_id))

    def review(self, row):
        self.reviews[(row["tenant_id"], row["revision_id"])] = row

    def approved(self, tenant, offset, limit):
        return [
            (self.revisions[key], row)
            for key, row in self.reviews.items()
            if key[0] == tenant and row["decision"] == "approved"
        ][offset : offset + limit]


def test_review_is_separate_tenant_scoped_and_withdrawal_refuses(monkeypatch):
    Store.revisions, Store.reviews = {}, {}
    monkeypatch.setattr(api, "LearningPathStore", Store)
    monkeypatch.setattr(api, "_client", lambda: object())
    available = {
        "a": EvidenceCandidate(
            evidence_id="a",
            source_id="s",
            source_title="Source",
            source_url="https://example.com",
            text="text",
            retrieval_source="test",
        )
    }

    class Resolver:
        def __init__(self, client):
            pass

        def resolve(self, ids, *, tenant_id, corpus_id):
            assert tenant_id == "tenant-a"
            return {
                evidence_id: available[evidence_id]
                for evidence_id in ids
                if evidence_id in available
            }

    monkeypatch.setattr(api, "EvidenceGovernanceStore", Resolver)
    author = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    reviewer = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    foreign = {"id": str(uuid4()), "tenant_id": "tenant-b"}
    row = api.create_draft(api.DraftInput(title="Path", evidence_ids=["a"]), author)
    revision = UUID(row["revision_id"])
    with pytest.raises(HTTPException) as self_review:
        api.approve(revision, author)
    assert self_review.value.status_code == 403
    with pytest.raises(HTTPException) as cross_tenant:
        api.approve(revision, foreign)
    assert cross_tenant.value.status_code == 404
    api.approve(revision, reviewer)
    with pytest.raises(HTTPException) as duplicate:
        api.approve(revision, reviewer)
    assert duplicate.value.status_code == 409
    assert api.read_path(revision, Response(), author)["steps"][0]["evidence_id"] == "a"
    assert api.list_paths(Response(), foreign, 0, 20) == {
        "paths": [],
        "offset": 0,
        "limit": 20,
        "next_offset": None,
    }
    with pytest.raises(HTTPException) as cross_read:
        api.read_path(revision, Response(), foreign)
    assert cross_read.value.status_code == 404
    available["b"] = available["a"].model_copy(update={"evidence_id": "b"})
    another = api.create_draft(api.DraftInput(title="Still available", evidence_ids=["b"]), author)
    another_revision = UUID(another["revision_id"])
    api.approve(another_revision, reviewer)
    del available["a"]
    with pytest.raises(HTTPException) as withdrawn:
        api.read_path(revision, Response(), author)
    assert withdrawn.value.status_code == 404
    assert api.list_paths(Response(), author, 0, 1) == {
        "paths": [],
        "offset": 0,
        "limit": 1,
        "next_offset": 1,
    }
    assert api.list_paths(Response(), author, 1, 1)["paths"][0]["path_id"] == str(another_revision)


def test_http_admin_requires_aal2_and_learner_response_is_not_cached(monkeypatch):
    Store.revisions, Store.reviews = {}, {}
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    assert client.post(
        "/api/learning-paths/drafts", json={"title": "x", "evidence_ids": ["a"]}
    ).status_code in (401, 403)
    user = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    app.dependency_overrides[api.get_current_user_from_supabase] = lambda: user
    monkeypatch.setattr(api, "_client", lambda: object())
    monkeypatch.setattr(api, "LearningPathStore", Store)
    response = client.get("/api/learning-paths")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    missing = client.get(f"/api/learning-paths/{uuid4()}")
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "private, no-store"
    draft = {"title": "Path", "evidence_ids": ["a"]}
    user.update(is_superuser=True, aal="aal1")
    assert client.post("/api/learning-paths/drafts", json=draft).status_code == 403
    user["aal"] = "aal2"
    invalid = client.post("/api/learning-paths/drafts", json={"title": "Path", "evidence_ids": []})
    assert invalid.status_code == 422
    assert invalid.headers["cache-control"] == "private, no-store"
    created = client.post("/api/learning-paths/drafts", json=draft)
    assert created.status_code == 201
    assert created.json()["tenant_id"] == "tenant-a"
