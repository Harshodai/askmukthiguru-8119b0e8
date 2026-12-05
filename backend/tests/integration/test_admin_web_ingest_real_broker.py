"""Real broker journey for the admin website URL ingestion adapter."""

from __future__ import annotations

import os
import time
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient
from redis import Redis


@pytest.mark.skipif(
    os.environ.get("WEB_INGEST_BROKER_INTEGRATION") != "1",
    reason="Requires the disposable website URL Redis/Celery/PostgREST stack",
)
def test_admin_website_url_retries_registers_correction_and_withdraws(monkeypatch):
    assert os.environ.get("IS_PRODUCTION", "").lower() == "false"
    parts = urlsplit(os.environ.get("CELERY_BROKER_URL", ""))
    assert (
        parts.scheme == "redis"
        and parts.hostname == "redis-test"
        and str(parts.port) == "6379"
        and parts.path == "/5"
        and not parts.query
        and not parts.username
        and not parts.password
    ), "Refusing unexpected Celery destination"
    assert os.environ.get("SUPABASE_URL") == "http://web-ingest-gateway:8000"
    assert os.environ.get("QDRANT_URL") == "http://qdrant:6333"

    from app.api import admin
    from app.config import settings
    from celery_config import celery_app

    assert celery_app.conf.task_always_eager is False
    tenant = f"web-ingest-{uuid4().hex}"
    actor = str(uuid4())
    corpus = os.environ.get("DEFAULT_CORPUS_ID", "")
    url = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
    version_key = os.environ["WEB_INGEST_FIXTURE_VERSION_KEY"]
    fail_next_key = os.environ["WEB_INGEST_FIXTURE_FAIL_NEXT_KEY"]
    attempt_key = os.environ["WEB_INGEST_FIXTURE_ATTEMPT_KEY"]

    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    # The fixture worker returns synthetic documents; this bypass is not egress evidence.
    monkeypatch.setattr("ingestion.web_ingest_pipeline._require_isolated_egress", lambda: None)
    app = FastAPI()
    app.include_router(admin.admin_router, prefix="/api/admin")
    app.dependency_overrides[admin._require_admin] = lambda: {
        "sub": actor,
        "tenant_id": tenant,
        "is_superuser": True,
    }

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        Redis.from_url(os.environ["CELERY_BROKER_URL"]) as redis,
    ):
        before = db.table("source_releases").select("id").eq("corpus_id", corpus).execute().data
        assert before == []
        redis.delete(version_key, fail_next_key, attempt_key)
        redis.set(version_key, "v1")
        redis.set(fail_next_key, "1")

        worker_ready = False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            replies = celery_app.control.inspect(timeout=1).ping() or {}
            if any("web-ingest-fixture@" in name for name in replies):
                worker_ready = True
                break
            time.sleep(0.25)
        assert worker_ready, "isolated website URL worker did not become ready"

        def enqueue() -> dict:
            with TestClient(app) as client:
                response = client.post(
                    "/api/admin/ingest-url",
                    json={"url": url, "mode": "static"},
                )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["url"] == url and body["status"] == "queued"
            assert body.get("task_id")
            return body

        first = enqueue()
        first_result = celery_app.AsyncResult(first["task_id"])
        try:
            result_v1 = first_result.get(timeout=45, propagate=True)
        except Exception as exc:  # make broker failure visible with task diagnostics
            raise AssertionError(f"website URL task failed: {first_result.info!r}") from exc
        assert result_v1["status"] == "ok"
        assert result_v1["publication_state"] == "pending_review"
        assert result_v1["spans_registered"] == 1
        assert first_result.info is not None
        assert int(redis.get(attempt_key) or 0) >= 2, "Celery did not retry the failed page fetch"
        assert int(redis.get(fail_next_key) or 0) == 0

        releases = (
            db.table("source_releases")
            .select("id,release_version,status,source_url,source_identity")
            .eq("corpus_id", corpus)
            .eq("source_url", url)
            .order("release_version")
            .execute()
            .data
        )
        assert len(releases) == 1
        release_v1 = releases[0]
        assert release_v1["release_version"] == 1
        assert release_v1["status"] == "pending"

        spans_v1 = (
            db.table("canonical_evidence")
            .select("evidence_id,original_text,source_title,tenant_id,release_id")
            .eq("release_id", release_v1["id"])
            .execute()
            .data
        )
        assert len(spans_v1) == 1
        assert spans_v1[0]["original_text"] == (
            "Observe the mind without division. Quiet attention brings clarity."
        )
        assert spans_v1[0]["source_title"] == "Synthetic teaching page v1"
        assert spans_v1[0]["tenant_id"] == tenant

        # Replaying an unchanged source must return the same release and span,
        # not create duplicate canonical rows or advance the release version.
        replay = enqueue()
        replay_result = celery_app.AsyncResult(replay["task_id"])
        try:
            result_replay = replay_result.get(timeout=45, propagate=True)
        except Exception as exc:
            raise AssertionError(
                f"idempotent website URL replay failed: {replay_result.info!r}"
            ) from exc
        assert result_replay["release_id"] == result_v1["release_id"]
        assert result_replay["spans_registered"] == 1
        releases_after_replay = (
            db.table("source_releases")
            .select("id,release_version,rights_status,status")
            .eq("corpus_id", corpus)
            .eq("source_url", url)
            .execute()
            .data
        )
        assert len(releases_after_replay) == 1
        assert releases_after_replay[0]["id"] == release_v1["id"]
        assert releases_after_replay[0]["release_version"] == 1
        assert releases_after_replay[0]["rights_status"] == "unverified"
        assert releases_after_replay[0]["status"] == "pending"
        assert (
            db.rpc(
                "resolve_active_evidence",
                {
                    "p_ids": [spans_v1[0]["evidence_id"]],
                    "p_corpus_id": corpus,
                    "p_tenant_id": tenant,
                },
            )
            .execute()
            .data
            == []
        ), "pending, unlicensed evidence must not become active retrieval evidence"
        assert (
            db.rpc(
                "resolve_active_evidence",
                {
                    "p_ids": [spans_v1[0]["evidence_id"]],
                    "p_corpus_id": corpus,
                    "p_tenant_id": f"foreign-{tenant}",
                },
            )
            .execute()
            .data
            == []
        ), "canonical evidence must not resolve across tenants"
        v1_events = (
            db.table("corpus_sync_outbox")
            .select("event_type,target_store,evidence_id")
            .eq("release_id", release_v1["id"])
            .execute()
            .data
        )
        assert len(v1_events) == 3, "idempotent retry must not duplicate durable projection events"
        assert {
            (event["event_type"], event["target_store"], event["evidence_id"])
            for event in v1_events
        } == {
            ("upsert_evidence", store, spans_v1[0]["evidence_id"])
            for store in ("qdrant", "memgraph", "okf")
        }

        # A changed page at the same URL creates a new pending release version.
        redis.set(version_key, "v2")
        second = enqueue()
        second_result = celery_app.AsyncResult(second["task_id"])
        try:
            result_v2 = second_result.get(timeout=45, propagate=True)
        except Exception as exc:
            raise AssertionError(
                f"corrected website URL task failed: {second_result.info!r}"
            ) from exc
        assert result_v2["publication_state"] == "pending_review"

        releases = (
            db.table("source_releases")
            .select(
                "id,release_version,status,source_url,source_identity,withdrawn_at,rights_status"
            )
            .eq("corpus_id", corpus)
            .eq("source_url", url)
            .order("release_version")
            .execute()
            .data
        )
        assert len(releases) == 2
        assert releases[0]["source_identity"] == releases[1]["source_identity"]
        release_v2 = releases[1]
        assert release_v2["release_version"] == 2
        assert release_v2["status"] == "pending"

        spans_v2 = (
            db.table("canonical_evidence")
            .select("evidence_id,original_text,source_title,tenant_id,release_id")
            .eq("release_id", release_v2["id"])
            .execute()
            .data
        )
        assert len(spans_v2) == 1
        assert spans_v2[0]["original_text"] == (
            "Observe the mind without division. Quiet attention opens into stillness."
        )
        assert spans_v2[0]["source_title"] == "Synthetic teaching page v2"
        assert spans_v2[0]["tenant_id"] == tenant
        assert release_v2["rights_status"] == "unverified"

        db.rpc(
            "withdraw_evidence_release",
            {"p_release_id": release_v2["id"], "p_reason": "synthetic fixture withdrawal"},
        ).execute()
        withdrawn = (
            db.table("source_releases")
            .select("withdrawn_at,withdrawal_reason,rights_status")
            .eq("id", release_v2["id"])
            .single()
            .execute()
            .data
        )
        assert withdrawn["withdrawn_at"]
        assert withdrawn["withdrawal_reason"] == "synthetic fixture withdrawal"
        assert withdrawn["rights_status"] == "revoked"
        assert (
            db.rpc(
                "resolve_active_evidence",
                {
                    "p_ids": [spans_v2[0]["evidence_id"]],
                    "p_corpus_id": corpus,
                    "p_tenant_id": tenant,
                },
            )
            .execute()
            .data
            == []
        ), "withdrawn canonical evidence must be excluded from active retrieval"
        v2_events = (
            db.table("corpus_sync_outbox")
            .select("event_type,target_store,evidence_id")
            .eq("release_id", release_v2["id"])
            .execute()
            .data
        )
        assert {
            (event["event_type"], event["target_store"], event["evidence_id"])
            for event in v2_events
        } == {
            (event_type, store, spans_v2[0]["evidence_id"])
            for event_type in ("upsert_evidence", "revoke_source")
            for store in ("qdrant", "memgraph", "okf")
        }
