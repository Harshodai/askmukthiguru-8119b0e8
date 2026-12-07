"""Admin supersede/enqueue routes: only the SQL function's own refusal (P0001) is a 409."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.main import app, get_current_user_from_supabase

URL = "/api/admin/evidence/projection/supersede"
BODY = {"dead_delivery_id": 5, "successor_delivery_id": 9, "reason": "corrected snapshot"}


class _Client:
    def __init__(self, outcome):
        self.outcome = outcome

    def rpc(self, name, params):
        assert name == "supersede_evidence_delivery"
        assert params["p_actor"] == "admin@example.com"
        outcome = self.outcome

        def execute():
            if isinstance(outcome, Exception):
                raise outcome
            return type("R", (), {"data": outcome})()

        return type("Q", (), {"execute": staticmethod(execute)})()


@pytest.fixture
def client():
    # Same admin/AAL2 override pattern as test_multi_guru_isolation_adr.py.
    app.dependency_overrides[get_current_user_from_supabase] = lambda: {
        "id": "admin-1",
        "email": "admin@example.com",
        "is_superuser": True,
        "aal": "aal2",
        "tenant_id": "tenant_a",
    }
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def _post(client, outcome):
    with patch("app.api.admin.telemetry_db._get_client", return_value=_Client(outcome)):
        return client.post(URL, json=BODY)


def test_success_is_200(client):
    resp = _post(client, True)
    assert resp.status_code == 200 and resp.json()["ok"] is True


def test_sql_refusal_is_409(client):
    err = APIError({"message": "successor must be strictly higher", "code": "P0001"})
    resp = _post(client, err)
    assert resp.status_code == 409
    assert "strictly higher" in resp.json()["detail"]


def test_other_database_error_is_not_a_409(client):
    # Why: a permission or connectivity fault must not be reported as an operator refusal.
    resp = _post(client, APIError({"message": "permission denied", "code": "42501"}))
    assert resp.status_code == 500
