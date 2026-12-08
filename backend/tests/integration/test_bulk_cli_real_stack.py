"""OPEN-ENG-05 real proof: the bulk CLI wires an explicit tenant end to end, and refuses without one.

Runs the real CLI (bulk_cli_fixture_runner.py) as a subprocess against the disposable
scheduled-playlist stack (real PostgreSQL/PostgREST with supabase migrations, real Redis
checkpoint store). Fixture-backed seams: caption transport and embedding vectors only.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from postgrest import SyncPostgrestClient

pytestmark = pytest.mark.skipif(
    not os.environ.get("SCHEDULED_PLAYLIST_BROKER_INTEGRATION"),
    reason="Requires the disposable scheduled-playlist stack (run_scheduled_playlist_broker.sh)",
)

POSTGREST_URL = "http://editorial-integration-rest:3000"
TENANT_A, TENANT_B = "bulk-cli-tenant-a", "bulk-cli-tenant-b"
CORPUS_ID = os.environ.get("DEFAULT_CORPUS_ID", "scheduled-playlist-fixture")


def _cli(*args: str, tenant_env: str | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("INGEST_TENANT_ID", "TENANT_ID")}
    # The governed flag is what makes a tenant mandatory; the compose env turns it on.
    assert env.get("CANONICAL_EVIDENCE_TIMED_CAPTION_INTAKE_ENABLED", "").lower() == "true"
    # The inherited PYTEST_CURRENT_TEST makes the telemetry/registry client report "unavailable"
    # (AGENTS.md ingestion invariant 5); the documented opt-in is safe here because
    # SUPABASE_URL is pinned to this project's disposable PostgREST gateway by the runner's guard.
    env["ALLOW_TELEMETRY_DB_IN_TESTS"] = "1"
    if tenant_env:
        env["INGEST_TENANT_ID"] = tenant_env
    return subprocess.run(
        [sys.executable, "-m", "tests.integration.bulk_cli_fixture_runner", *args],
        capture_output=True,
        text=True,
        timeout=240,
        env=env,
        check=False,
    )


def _db() -> SyncPostgrestClient:
    return SyncPostgrestClient(POSTGREST_URL)


def _evidence(video_id: str) -> list[dict]:
    db = _db()
    releases = (
        db.table("source_releases").select("id").eq("source_identity", video_id).execute().data
    )
    rows: list[dict] = []
    for rel in releases:
        rows += (
            db.table("canonical_evidence")
            .select("evidence_id,tenant_id,original_text")
            .eq("release_id", rel["id"])
            .execute()
            .data
        )
    return rows


def _url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def test_explicit_tenant_lands_rows_under_that_tenant_only():
    a = _cli("--url", _url("BulkCliA001"), "--tenant-id", TENANT_A, "--disable-okf")
    assert a.returncode == 0, (a.stdout[-2000:], a.stderr[-3000:])
    b = _cli(
        "--url", _url("BulkCliB001"), "--disable-okf", tenant_env=TENANT_B
    )  # env route, no flag
    assert b.returncode == 0, (b.stdout[-2000:], b.stderr[-3000:])

    print(a.stderr[-6000:], b.stderr[-3000:])  # shown by pytest only on failure
    rows_a, rows_b = _evidence("BulkCliA001"), _evidence("BulkCliB001")
    # CLI output rides on the failure message: a "complete" exit code can hide a per-source failure.
    assert rows_a and {r["tenant_id"] for r in rows_a} == {TENANT_A}, (rows_a, a.stderr[-3500:])
    assert rows_b and {r["tenant_id"] for r in rows_b} == {TENANT_B}, (rows_b, b.stderr[-3500:])
    # Whole-registry check: each tenant's rows contain only its own fixture text (alpha/beta).
    db = _db()
    for tenant, own, other in ((TENANT_A, "alpha", "beta"), (TENANT_B, "beta", "alpha")):
        mine = (
            db.table("canonical_evidence")
            .select("original_text")
            .eq("tenant_id", tenant)
            .execute()
            .data
        )
        assert mine and all(
            own in r["original_text"].lower() and other not in r["original_text"].lower()
            for r in mine
        ), mine


def test_missing_tenant_refuses_and_writes_nothing():
    res = _cli("--url", _url("BulkCliN001"), "--disable-okf")
    assert res.returncode == 2, (res.returncode, res.stdout[-1500:], res.stderr[-1500:])
    assert "tenant_id" in res.stdout, res.stdout
    assert _evidence("BulkCliN001") == []
    assert (
        _db()
        .table("source_releases")
        .select("id")
        .eq("source_identity", "BulkCliN001")
        .execute()
        .data
        == []
    )


def test_all_sources_failing_exits_nonzero_and_is_not_complete():
    # §26.4.5: an empty caption track makes the real intake reject the source; the CLI must not
    # report success (it used to print "complete" and exit 0).
    res = _cli("--url", _url("BulkCliF001"), "--tenant-id", TENANT_A, "--disable-okf")
    assert res.returncode == 1, (res.returncode, res.stdout[-1500:])
    assert "Status: failed" in res.stdout and "complete" not in res.stdout.split("Status:")[1][:20]
    assert _evidence("BulkCliF001") == []


def test_mixed_success_and_failure_exits_with_partial_failure_code(tmp_path):
    urls = tmp_path / "urls.txt"
    urls.write_text(f"{_url('BulkCliM001')}\n{_url('BulkCliF002')}\n")
    res = _cli("--input", str(urls), "--tenant-id", TENANT_A, "--disable-okf", "--workers", "1")
    assert res.returncode == 3, (res.returncode, res.stdout[-1500:])
    assert "Status: partial_failure" in res.stdout, res.stdout
    # the successful half is really registered under the tenant; the failed half is not
    rows = _evidence("BulkCliM001")
    assert rows and {r["tenant_id"] for r in rows} == {TENANT_A}
    assert _evidence("BulkCliF002") == []
