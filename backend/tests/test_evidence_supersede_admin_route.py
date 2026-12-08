"""Admin supersede/enqueue routes: only the SQL function's own refusal (P0001) is a 409."""

from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.main import app, get_current_user_from_supabase

URL = "/api/admin/evidence/projection/supersede"
ENQUEUE_URL = "/api/admin/evidence/projection/enqueue-successor"
BODY = {"dead_delivery_id": 5, "successor_delivery_id": 9, "reason": "corrected snapshot"}


class _Client:
    def __init__(self, outcome, *, expected_rpc="supersede_evidence_delivery"):
        self.outcome = outcome
        self.expected_rpc = expected_rpc

    def rpc(self, name, params):
        assert name == self.expected_rpc
        if name == "supersede_evidence_delivery":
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


def _post_enqueue(client, outcome):
    with patch(
        "app.api.admin.telemetry_db._get_client",
        return_value=_Client(outcome, expected_rpc="enqueue_evidence_delivery_successor"),
    ):
        return client.post(ENQUEUE_URL, json={"dead_delivery_id": 5})


def test_enqueue_successor_success_and_idempotent_empty(client):
    row = {"id": 9, "target_store": "memgraph", "status": "pending"}
    resp = _post_enqueue(client, [row])
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "dead_delivery_id": 5, "pending_deliveries": [row]}

    retry_resp = _post_enqueue(client, [])
    assert retry_resp.status_code == 200
    assert retry_resp.json() == {"ok": True, "dead_delivery_id": 5, "pending_deliveries": []}


def test_enqueue_successor_sql_refusal_is_409_and_other_db_error_is_500(client):
    err = APIError({"message": "only a dead-lettered governed delivery", "code": "P0001"})
    resp = _post_enqueue(client, err)
    assert resp.status_code == 409
    assert "dead-lettered" in resp.json()["detail"]

    perm_err = APIError({"message": "permission denied", "code": "42501"})
    assert _post_enqueue(client, perm_err).status_code == 500


# --- contextual re-ingest routes: the worker check is blocking, so it must run off the loop ---
REINGEST_ROUTES = [
    ("/api/admin/contextual-reingest/dry-run", {}),
    ("/api/admin/contextual-reingest", {}),
]


@pytest.mark.parametrize(("url", "body"), REINGEST_ROUTES)
def test_contextual_reingest_without_worker_is_503_and_check_runs_in_a_thread(client, url, body):
    calls = []

    async def fake_to_thread(fn, *args, **kwargs):
        calls.append(fn)
        return fn(*args, **kwargs)  # run it for real so the 503 comes from the production check

    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

    with (
        patch("app.api.admin.asyncio.to_thread", fake_to_thread),
        patch(
            "ingest.youtube_loader._require_untrusted_ingest_worker",
            side_effect=WebFetchEgressUnavailable("no ingest_untrusted worker"),
        ),
    ):
        resp = client.post(url, json=body)
    assert resp.status_code == 503
    assert "temporarily unavailable" in resp.json()["detail"]
    from app.api.admin import _require_contextual_reingest_worker

    assert _require_contextual_reingest_worker in calls


def test_require_worker_helper_maps_egress_error_to_503():
    from app.api.admin import _require_contextual_reingest_worker
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

    with patch(
        "ingest.youtube_loader._require_untrusted_ingest_worker",
        side_effect=WebFetchEgressUnavailable("x"),
    ):
        with pytest.raises(HTTPException) as exc:
            _require_contextual_reingest_worker()
    assert exc.value.status_code == 503
