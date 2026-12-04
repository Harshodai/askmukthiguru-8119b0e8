"""Membership discovery never accepts an actor or leaks unrelated fields."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.organizations import router
from services.auth_service import require_admin

USER = "11111111-1111-4111-8111-111111111111"
ORG = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


class Store:
    def __init__(self):
        self.rows = [
            {
                "organizations": [
                    {
                        "id": ORG,
                        "name": "Team",
                        "permissions": ["editorial.read"],
                        "tenant_id": "private",
                    }
                ]
            }
        ]
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return self

    def execute(self):
        if isinstance(self.rows, Exception):
            raise self.rows
        return SimpleNamespace(data=self.rows)


@pytest.fixture
def setup(monkeypatch):
    app = FastAPI()
    user = {"id": USER, "aal": "aal2", "is_superuser": True}
    app.dependency_overrides[require_admin] = lambda: user
    app.include_router(router)
    store = Store()
    monkeypatch.setattr("app.api.organizations.telemetry_db._get_client", lambda: store)
    return TestClient(app), store, user


def test_actor_from_auth_minimal_response_no_cache(setup):
    client, store, _ = setup
    response = client.get("/api/organizations?user_id=22222222-2222-4222-8222-222222222222")
    assert response.json() == {
        "organizations": [{"id": ORG, "name": "Team", "permissions": ["editorial.read"]}]
    }
    assert response.headers["cache-control"] == "private, no-store"
    assert store.calls == [("list_user_organizations", {"p_user_id": USER})]


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"organizations": None}],
        [{"organizations": [{"id": ORG, "name": "Team", "permissions": ["unknown"]}]}],
        [{"organizations": [{}] * 501}],
        RuntimeError("offline"),
    ],
)
def test_failure_closes_discovery(setup, rows):
    client, store, _ = setup
    store.rows = rows
    assert client.get("/api/organizations").status_code == 503


def test_anonymous_and_aal1_rejected(setup):
    client, _, user = setup
    user["aal"] = "aal1"
    assert client.get("/api/organizations").status_code == 403
    user.update(aal="aal2", is_anonymous=True)
    assert client.get("/api/organizations").status_code == 403
