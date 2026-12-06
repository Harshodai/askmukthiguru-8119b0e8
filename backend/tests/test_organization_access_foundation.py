"""Authorization foundation: identity comes from auth and failures close access."""

from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from services.auth_service import require_aal2
from services.organization_access import require_organization_permission

ORG = "22222222-2222-4222-8222-222222222222"
USER = "11111111-1111-4111-8111-111111111111"
OTHER = "33333333-3333-4333-8333-333333333333"


class Store:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return self

    def execute(self):
        if isinstance(self.rows, Exception):
            raise self.rows
        return SimpleNamespace(data=self.rows)


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.dependency_overrides[require_aal2] = lambda: {"id": USER, "aal": "aal2"}

    @app.get("/")
    async def endpoint(access=Depends(require_organization_permission("editorial.write"))):
        return {"tenant": access.tenant_id, "user": str(access.user_id)}

    store = Store([{"tenant_id": f"org_{ORG}", "permissions": ["editorial.write"]}])
    monkeypatch.setattr("services.organization_access.telemetry_db._get_client", lambda: store)
    return TestClient(app), store, app


def test_identity_comes_from_auth_and_selector_is_explicit(client):
    http, store, _ = client
    assert http.get("/").status_code == 422
    assert http.get("/", headers={"X-Organization-ID": "bad"}).status_code == 422
    response = http.get("/", headers={"X-Organization-ID": ORG, "X-User-ID": OTHER})
    assert response.json() == {"tenant": f"org_{ORG}", "user": USER}
    assert store.calls == [
        ("resolve_organization_access", {"p_organization_id": ORG, "p_user_id": USER})
    ]


@pytest.mark.parametrize(
    "rows",
    [
        [
            {
                "tenant_id": "org_33333333-3333-4333-8333-333333333333",
                "permissions": ["editorial.write"],
            }
        ],
        [],
        [{"tenant_id": f"org_{ORG}", "permissions": ["editorial.read"]}],
        [{"tenant_id": "", "permissions": ["editorial.write"]}],
        [{"tenant_id": f"org_{ORG}", "permissions": ["editorial.write", "unknown"]}],
        [{"tenant_id": f"org_{ORG}", "permissions": ["editorial.write"]}] * 2,
        None,
    ],
)
def test_membership_and_permission_fail_closed(client, rows):
    http, store, _ = client
    store.rows = rows
    assert http.get("/", headers={"X-Organization-ID": ORG}).status_code == 403


def test_revocation_and_store_failure_are_not_cached(client):
    http, store, _ = client
    assert http.get("/", headers={"X-Organization-ID": ORG}).status_code == 200
    store.rows = []
    assert http.get("/", headers={"X-Organization-ID": ORG}).status_code == 403
    store.rows = RuntimeError("offline")
    assert http.get("/", headers={"X-Organization-ID": ORG}).status_code == 503


@pytest.mark.parametrize(
    "user",
    [
        {"id": USER, "aal": "aal1"},
        {"id": USER, "aal": "aal2", "is_anonymous": True},
        {"id": "anonymous", "aal": "aal2"},
    ],
)
def test_reject_untrusted_identity_even_if_dependency_overridden(client, user):
    http, store, app = client
    app.dependency_overrides[require_aal2] = lambda: user
    assert http.get("/", headers={"X-Organization-ID": ORG}).status_code == 403
    assert not store.calls


def test_unknown_permission_rejected():
    with pytest.raises(ValueError):
        require_organization_permission("editorial.everything")
