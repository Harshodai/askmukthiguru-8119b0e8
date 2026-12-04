"""Signed fixture JWTs through FastAPI and disposable governed Postgres/PostgREST."""

import asyncio
import hashlib
import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient
from postgrest.exceptions import APIError

from app import telemetry_db
from app.api import learning_paths
from app.api.memory import _delete_supabase_memory_rows
from app.config import settings
from app.dependencies import get_container_async
from services.auth_service import SupabaseAuthStrategy
from services.evidence_governance import EvidenceGovernanceStore
from services.personalization import restore_fence

_REAL_IS_SERVING_ALLOWED = restore_fence.is_serving_allowed


@pytest.mark.skipif(
    os.environ.get("LEARNING_PATH_DISPOSABLE") != "1", reason="Disposable stack only"
)
def test_signed_tenant_path_review_and_withdrawal(monkeypatch):
    client = SyncPostgrestClient("http://rest:3000")
    monkeypatch.setattr(restore_fence, "is_serving_allowed", _REAL_IS_SERVING_ALLOWED)
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)
    monkeypatch.setattr(settings, "default_corpus_id", "learning-fixture")
    monkeypatch.setattr(settings, "jwt_secret", "disposable-learning-path-only-secret")
    monkeypatch.setattr(settings, "supabase_url", "http://127.0.0.1:54321")
    monkeypatch.setattr(settings, "supabase_jwt_audience", "authenticated")
    author, reviewer, learner, foreign = (
        "aa000000-0000-4000-8000-000000000001",
        "aa000000-0000-4000-8000-000000000002",
        "aa000000-0000-4000-8000-000000000003",
        "aa000000-0000-4000-8000-000000000004",
    )

    async def admin_lookup(self, user_id, jwt_token=None):
        return user_id in {author, reviewer}

    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", admin_lookup)

    def token(actor, tenant="fixture-a", aal="aal1"):
        return jwt.encode(
            {
                "sub": actor,
                "tenant_id": tenant,
                "role": "authenticated",
                "aal": aal,
                "aud": "authenticated",
                "iss": "http://127.0.0.1:54321/auth/v1",
                "exp": int(time.time()) + 300,
            },
            settings.jwt_secret,
            algorithm="HS256",
        )

    def headers(actor, tenant="fixture-a", aal="aal1"):
        return {"Authorization": f"Bearer {token(actor, tenant, aal)}"}

    evidence_id, source_id = str(uuid4()), str(uuid4())
    text, url = "Fixture teaching.", f"https://example.invalid/{source_id}"
    release = (
        client.rpc(
            "register_evidence_source",
            {
                "p_corpus_id": "learning-fixture",
                "p_tenant_id": "fixture-a",
                "p_source_url": url,
                "p_source_identity": source_id,
                "p_checksum": "fixture-release",
                "p_spans": [
                    {
                        "evidence_id": evidence_id,
                        "source_id": source_id,
                        "source_type": "video",
                        "canonical_uri": url,
                        "source_version": "1",
                        "original_text": text,
                        "start_time_ms": 0,
                        "end_time_ms": 1000,
                        "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                    }
                ],
            },
        )
        .execute()
        .data
    )
    client.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": evidence_id,
            "teacher_id": "preethaji",
            "reviewer_id": reviewer,
            "evidence_ref": "fixture speaker review",
        }
    ).execute()
    client.rpc(
        "approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}
    ).execute()
    client.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "fixture rights"}
    ).eq("id", release).execute()
    client.rpc("activate_source_release", {"p_release_id": release}).execute()

    app = FastAPI()
    app.include_router(learning_paths.router)

    async def fixture_container():
        return SimpleNamespace(supabase_client=client)

    app.dependency_overrides[get_container_async] = fixture_container
    with TestClient(app) as http:
        assert (
            http.post(
                "/api/learning-paths/drafts",
                headers=headers(author),
                json={"title": "Fixture", "evidence_ids": [evidence_id]},
            ).status_code
            == 403
        )
        created = http.post(
            "/api/learning-paths/drafts",
            headers=headers(author, aal="aal2"),
            json={"title": "Fixture", "evidence_ids": [evidence_id]},
        )
        assert created.status_code == 201, created.text
        revision = created.json()["revision_id"]
        assert (
            http.post(
                f"/api/learning-paths/{revision}/approve", headers=headers(author, aal="aal2")
            ).status_code
            == 403
        )
        approved = http.post(
            f"/api/learning-paths/{revision}/approve", headers=headers(reviewer, aal="aal2")
        )
        assert approved.status_code == 200, approved.text
        result = http.get(f"/api/learning-paths/{revision}", headers=headers(learner))
        assert result.status_code == 200, result.text
        assert result.headers["cache-control"] == "private, no-store"
        assert result.json()["steps"][0]["source_url"] == url
        assert (
            http.get(
                f"/api/learning-paths/{revision}/progress", headers=headers(learner)
            ).status_code
            == 403
        )
        receipt = (
            client.table("memory_consent_receipts")
            .insert(
                {
                    "user_id": learner,
                    "tenant_id": "fixture-a",
                    "consent_version": "memory-v1",
                    "granted": True,
                }
            )
            .execute()
            .data[0]
        )
        assert receipt["id"]
        progress = http.get(f"/api/learning-paths/{revision}/progress", headers=headers(learner))
        assert progress.status_code == 200, progress.text
        assert progress.json()["completed_evidence_ids"] == []
        saved = http.post(
            f"/api/learning-paths/{revision}/progress",
            headers=headers(learner),
            json={"evidence_id": evidence_id, "completed": True},
        )
        assert saved.status_code == 201, saved.text
        assert saved.headers["cache-control"] == "private, no-store"
        assert http.get(
            f"/api/learning-paths/{revision}/progress", headers=headers(learner)
        ).json()["completed_evidence_ids"] == [evidence_id]
        watermark = datetime.now(UTC)
        restore_fence.set_fence(
            client, snapshot_watermark=watermark, reason="disposable restore fixture"
        )
        progress_url = f"/api/learning-paths/{revision}/progress"
        for response in (
            http.get(progress_url, headers=headers(learner)),
            http.post(
                progress_url,
                headers=headers(learner),
                json={"evidence_id": evidence_id, "completed": False},
            ),
        ):
            assert response.status_code == 503, response.text
            assert response.json()["detail"] == "restore replay pending"
        assert (
            http.get(f"/api/learning-paths/{revision}", headers=headers(learner)).status_code == 200
        )
        restore_fence.clear_fence(client, ledger_high_water=watermark)
        assert http.get(progress_url, headers=headers(learner)).json()[
            "completed_evidence_ids"
        ] == [evidence_id]
        assert (
            http.get(
                f"/api/learning-paths/{revision}/progress",
                headers=headers(foreign, "fixture-b"),
            ).status_code
            == 404
        )
        revoked_receipt = (
            client.table("memory_consent_receipts")
            .insert(
                {
                    "user_id": learner,
                    "tenant_id": "fixture-a",
                    "consent_version": "memory-v1",
                    "granted": False,
                }
            )
            .execute()
            .data[0]
        )
        assert (
            http.get(
                f"/api/learning-paths/{revision}/progress", headers=headers(learner)
            ).status_code
            == 403
        )
        client.table("memory_consent_receipts").insert(
            {
                "user_id": learner,
                "tenant_id": "fixture-a",
                "consent_version": "memory-v1",
                "granted": True,
            }
        ).execute()
        progress_after_reconsent = http.get(
            f"/api/learning-paths/{revision}/progress", headers=headers(learner)
        )
        assert progress_after_reconsent.status_code == 200
        assert progress_after_reconsent.json()["completed_evidence_ids"] == []
        with pytest.raises(APIError) as stale_receipt:
            client.table("learning_path_progress").insert(
                {
                    "tenant_id": "fixture-a",
                    "user_id": learner,
                    "revision_id": revision,
                    "evidence_id": evidence_id,
                    "event_type": "completed",
                    "consent_receipt_id": revoked_receipt["id"],
                }
            ).execute()
        assert stale_receipt.value.code == "42501"
        assert (
            http.post(
                f"/api/learning-paths/{revision}/progress",
                headers=headers(learner),
                json={"evidence_id": evidence_id, "completed": True},
            ).status_code
            == 201
        )
        deleted = asyncio.run(
            _delete_supabase_memory_rows(
                client, "learning_path_progress", learner, tenant_id="fixture-a"
            )
        )
        assert deleted == 2
        remaining = (
            client.table("learning_path_progress")
            .select("id")
            .eq("tenant_id", "fixture-a")
            .eq("user_id", learner)
            .execute()
            .data
        )
        assert remaining == []
        assert (
            http.get(
                f"/api/learning-paths/{revision}", headers=headers(foreign, "fixture-b")
            ).status_code
            == 404
        )
        EvidenceGovernanceStore(client).withdraw(release, "fixture withdrawal")
        assert (
            http.get(f"/api/learning-paths/{revision}", headers=headers(learner)).status_code == 404
        )
