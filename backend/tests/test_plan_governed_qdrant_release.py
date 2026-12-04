"""Unit coverage for the read-only governed Qdrant release planner."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).parents[2] / "scripts/ops/plan_governed_qdrant_release.py"
_SPEC = importlib.util.spec_from_file_location("plan_governed_qdrant_release", _SCRIPT)
assert _SPEC and _SPEC.loader
_planner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_planner)


def _row(**overrides):
    row = {
        "evidence_id": "e1",
        "source_id": "source-1",
        "tenant_id": "tenant-1",
        "corpus_id": "corpus-1",
        "source_version": "v1",
        "release_version": "v1",
        "content_hash": "hash-1",
        "computed_content_hash": "hash-1",
        "release_checksum": "checksum-1",
        "content_checksum": "checksum-1",
        "release_id": "release-1",
        "chunker_version": "adaptive_v1",
        "canonical_uri": "https://example.test/source-1",
        "source_url": "https://example.test/source-1",
        "verification_status": "verified",
        "status": "active",
        "withdrawn_at": None,
        "rights_status": "licensed",
        "rights_basis_ref": "license-1",
        "approved_by": "owner-1",
        "approved_at": "2026-12-01T00:00:00Z",
        "speaker_verified": True,
        "teacher_id": "guru-1",
        "reviewer_id": "reviewer-1",
        "evidence_ref": "review-1",
        "reviewed_at": "2026-12-01T00:00:00Z",
    }
    row.update(overrides)
    return row


def test_checkpoint_binds_review_state_and_outbox_watermark():
    checkpoint = _planner.build_checkpoint(
        rows=[_row()],
        tenant="tenant-1",
        corpus="corpus-1",
        target="governed_evidence_candidate",
        active_collection="governed_evidence_active",
        collections=set(),
        aliases=set(),
        dense_dimension=3,
        index_contract={"model": "fixture"},
        outbox_watermark=17,
    )

    assert checkpoint["qdrant_outbox_watermark"] == 17
    assert len(checkpoint["speaker_review_state_sha256"]) == 64
    assert checkpoint["expected_points"][0]["speaker_review_fingerprint"]
    assert checkpoint["canonical_snapshot_sha256"]


@pytest.mark.parametrize(
    "changed", [{"reviewer_id": "reviewer-2"}, {"rights_basis_ref": "license-2"}]
)
def test_checkpoint_changes_when_a_review_decision_changes(changed):
    common = dict(
        tenant="tenant-1",
        corpus="corpus-1",
        target="governed_evidence_candidate",
        active_collection="",
        collections=set(),
        aliases=set(),
        dense_dimension=3,
        index_contract={},
        outbox_watermark=17,
    )
    baseline = _planner.build_checkpoint(rows=[_row()], **common)
    updated = _planner.build_checkpoint(rows=[_row(**changed)], **common)
    assert baseline["expected_point_ids_sha256"] == updated["expected_point_ids_sha256"]
    assert baseline["canonical_snapshot_sha256"] != updated["canonical_snapshot_sha256"]


@pytest.mark.parametrize("speaker_verified", ["false", 0, None])
def test_planner_refuses_non_boolean_speaker_verification(speaker_verified):
    with pytest.raises(_planner.ReleasePlanError, match="must be a boolean"):
        _planner.build_checkpoint(
            rows=[_row(speaker_verified=speaker_verified)],
            tenant="tenant-1",
            corpus="corpus-1",
            target="governed_evidence_candidate",
            active_collection="governed_evidence_active",
            collections=set(),
            aliases=set(),
            dense_dimension=3,
            index_contract={"model": "fixture"},
            outbox_watermark=17,
        )


def test_checkpoint_excludes_resolver_ineligible_rows():
    for field, value in (
        ("canonical_uri", "https://example.test/other"),
        ("verification_status", "quarantined"),
        ("release_checksum", "different"),
        ("content_hash", "different"),
    ):
        with pytest.raises(_planner.ReleasePlanError, match="no active, licensed"):
            _planner.build_checkpoint(
                rows=[_row(**{field: value})],
                tenant="tenant-1",
                corpus="corpus-1",
                target="governed_evidence_candidate",
                active_collection="governed_evidence_active",
                collections=set(),
                aliases=set(),
                dense_dimension=3,
                index_contract={"model": "fixture"},
                outbox_watermark=0,
            )


def test_registry_rows_and_outbox_watermark_share_one_scoped_snapshot(monkeypatch):
    calls = []

    class Cursor:
        description = [SimpleNamespace(name="evidence_id")]

        def execute(self, query, params=None):
            calls.append((query, params))

        def fetchall(self):
            return [("e1",)]

        def fetchone(self):
            return (17,)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    class Connection:
        def cursor(self):
            return Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    connects = []
    fake_psycopg = SimpleNamespace(
        connect=lambda **kwargs: connects.append(kwargs) or Connection(),
    )
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setattr(
        _planner,
        "_local_pg_params",
        lambda _dsn: {"host": "127.0.0.1", "hostaddr": "127.0.0.1"},
    )

    rows, watermark = _planner.load_registry_snapshot(
        "postgresql://127.0.0.1/test", "tenant-a", "corpus-a"
    )

    assert connects == [{"host": "127.0.0.1", "hostaddr": "127.0.0.1"}]
    assert len(calls) == 3
    assert calls[0][0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    assert calls[1][1] == calls[2][1] == ("tenant-a", "corpus-a")
    assert "e.tenant_id = %s AND r.corpus_id = %s" in calls[1][0]
    assert "e.tenant_id = %s AND r.corpus_id = %s" in calls[2][0]
    assert rows == [{"evidence_id": "e1"}]
    assert watermark == 17


@pytest.mark.parametrize(
    "dsn",
    [
        "host=127.0.0.1 hostaddr=192.0.2.1 dbname=test",
        "host=192.0.2.1 hostaddr=127.0.0.1 dbname=test",
        "host=127.0.0.1 service=remote dbname=test",
        "host=127.0.0.1 hostaddr=127.0.0.1,192.0.2.1 dbname=test",
    ],
)
def test_postgres_effective_endpoint_rejects_nonlocal_routing(dsn, monkeypatch):
    def parse(value):
        return dict(part.split("=", 1) for part in value.split())

    monkeypatch.setitem(
        sys.modules,
        "psycopg.conninfo",
        SimpleNamespace(conninfo_to_dict=parse),
    )
    with pytest.raises(_planner.ReleasePlanError):
        _planner._local_pg_params(dsn)


def test_postgres_effective_endpoint_pins_numeric_loopback(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "psycopg.conninfo",
        SimpleNamespace(conninfo_to_dict=lambda _dsn: {"host": "127.0.0.1"}),
    )
    params = _planner._local_pg_params("host=127.0.0.1 dbname=test")
    assert params["hostaddr"] == "127.0.0.1"


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:6333",
        "http://localhost:6333",
        "http://127.0.0.1:6333/proxy",
        "http://127.0.0.1:6333/?host=remote",
        "http://user:pass@127.0.0.1:6333",
    ],
)
def test_qdrant_endpoint_rejects_nonliteral_or_routed_urls(url):
    with pytest.raises(_planner.ReleasePlanError):
        _planner._local_qdrant_endpoint(url)


@pytest.mark.parametrize(
    "status,body,error",
    [
        (302, {"url": "http://192.0.2.1"}, "HTTP 302"),
        (200, {"status": "ok"}, "incomplete inventory"),
    ],
)
def test_qdrant_metadata_refuses_redirect_and_incomplete_inventory(
    monkeypatch, status, body, error
):
    class Response:
        def __init__(self):
            self.status = status

        def read(self, _limit):
            return json.dumps(body).encode()

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == 6333 and timeout == 5

        def request(self, method, path, headers):
            assert method == "GET" and path == "/collections"

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(_planner.http.client, "HTTPConnection", Connection)
    with pytest.raises(_planner.ReleasePlanError, match=error):
        _planner.inspect_qdrant("http://127.0.0.1:6333", "governed_evidence_fixture")
