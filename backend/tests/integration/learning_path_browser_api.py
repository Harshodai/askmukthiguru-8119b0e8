"""Disposable real-router host for the learning-path browser acceptance test.

This module is only used by compose.learning-path-browser.yml. It seeds wholly
synthetic governed evidence into the disposable PostgREST database, mounts the
real learning-path router, and exposes one keyed withdrawal helper so Playwright
can exercise the same governance RPC used by the service.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from postgrest import SyncPostgrestClient
from starlette.responses import JSONResponse

from app import telemetry_db
from app.api import learning_paths
from app.config import settings
from services.evidence_governance import EvidenceGovernanceStore

if os.environ.get("LEARNING_PATH_DISPOSABLE") != "1":
    raise RuntimeError("The learning-path browser API is only available in its disposable stack")

fixture_secret = os.environ.get("LEARNING_PATH_FIXTURE_SECRET", "")
if fixture_secret != "learning-path-browser-fixture-only":
    raise RuntimeError("Missing disposable learning-path fixture secret")

settings.default_corpus_id = "learning-fixture"
settings.default_tenant_id = "fixture-a"
settings.supabase_jwt_audience = "authenticated"
postgrest_url = os.environ.get("LEARNING_PATH_POSTGREST_URL", "http://rest:3000")
if postgrest_url != "http://rest:3000":
    raise RuntimeError("Browser fixture must use only its disposable PostgREST service")
auth_port = int(os.environ.get("LEARNING_PATH_AUTH_PORT", "55321"))
settings.supabase_url = os.environ.get("SUPABASE_URL", f"http://127.0.0.1:{auth_port}")
auth_origin = urlparse(settings.supabase_url)
if (
    auth_port not in {54321, 55321}
    or auth_origin.hostname not in {"127.0.0.1", "localhost"}
    or auth_origin.port != auth_port
):
    raise RuntimeError("Browser fixture accepts only the approved loopback Supabase Auth ports")
settings.jwt_secret = os.environ.get("JWT_SECRET", "")
if settings.jwt_secret != "disposable-learning-path-only-secret":
    raise RuntimeError("Browser fixture requires its isolated HS256 fallback secret")

jwks_path = os.environ.get("LEARNING_PATH_JWKS_FILE", "/run/learning-path-jwks.json")
with open(jwks_path, encoding="utf-8") as jwks_file:
    jwks_document = json.load(jwks_file)
keys = jwks_document.get("keys") if isinstance(jwks_document, dict) else None
if not isinstance(keys, list) or not keys:
    raise RuntimeError("Mounted local Auth JWKS document has no public keys")
private_jwk_members = {"d", "p", "q", "dp", "dq", "qi", "k"}
if any(not isinstance(key, dict) or private_jwk_members.intersection(key) for key in keys):
    raise RuntimeError("Only public JWKS keys may be mounted into the browser fixture")
settings.supabase_jwks_url = "http://127.0.0.1:8000/__test/jwks"

db = SyncPostgrestClient(postgrest_url)
telemetry_db._get_client = lambda: db  # type: ignore[assignment]

for attempt in range(60):
    try:
        httpx.get(postgrest_url, timeout=1.0).raise_for_status()
        break
    except (httpx.HTTPError, httpx.TimeoutException):
        if attempt == 59:
            raise RuntimeError("Disposable PostgREST did not become ready")
        time.sleep(1)


def _seed() -> dict:
    tenant, corpus = "fixture-a", "learning-fixture"
    source_ids = [str(uuid4()), str(uuid4())]
    evidence_ids = [str(uuid4()), str(uuid4())]
    revision_id = str(uuid4())
    reviewer_id = str(uuid4())
    path_title = f"Synthetic attention path {revision_id[:8]}"
    titles = ["Synthetic first lesson", "Synthetic next lesson"]
    urls = [f"https://example.invalid/learning-fixture/{source_id}" for source_id in source_ids]
    releases: list[str] = []

    # Why (fixture, not code): the M4 speaker-review trigger refuses a teacher
    # registered only for another tenant ('oneness'); give this synthetic
    # tenant its own registry row instead of loosening the trigger.
    db.table("teacher_registry").upsert(
        {
            "tenant_id": tenant,
            "teacher_id": "preethaji",
            "display_name": "Sri Preethaji",
            "confirming_review_choice": "sri_preethaji",
            "aliases": ["preethaji"],
        },
        on_conflict="tenant_id,teacher_id",
    ).execute()

    for index, (source_id, evidence_id, title, url) in enumerate(
        zip(source_ids, evidence_ids, titles, urls, strict=True)
    ):
        text = f"Synthetic learning-path teaching {index + 1}."
        release = (
            db.rpc(
                "register_evidence_source",
                {
                    "p_corpus_id": corpus,
                    "p_tenant_id": tenant,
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
                            "source_title": title,
                        }
                    ],
                },
            )
            .execute()
            .data
        )
        release_id = str(release)
        releases.append(release_id)
        db.table("evidence_speaker_reviews").insert(
            {
                "evidence_id": evidence_id,
                "teacher_id": "preethaji",
                "reviewer_id": reviewer_id,
                "evidence_ref": "synthetic browser fixture; no teacher attribution claim",
            }
        ).execute()
        db.rpc(
            "approve_source_release",
            {"p_release_id": release_id, "p_approved_by": reviewer_id},
        ).execute()
        db.table("source_releases").update(
            {"rights_status": "licensed", "rights_basis_ref": "synthetic fixture only"}
        ).eq("id", release_id).execute()
        db.rpc("activate_source_release", {"p_release_id": release_id}).execute()

    db.table("learning_path_revisions").insert(
        {
            "revision_id": revision_id,
            "tenant_id": tenant,
            "corpus_id": corpus,
            "title": path_title,
            "evidence_ids": evidence_ids,
            "prerequisites": [
                {
                    "before": evidence_ids[0],
                    "after": evidence_ids[1],
                    "explanation": "Synthetic prerequisite rationale for this fixture.",
                }
            ],
            "author_id": str(uuid4()),
        }
    ).execute()
    db.table("learning_path_reviews").insert(
        {
            "revision_id": revision_id,
            "tenant_id": tenant,
            "reviewer_id": reviewer_id,
            "decision": "approved",
        }
    ).execute()
    return {
        "path_id": revision_id,
        "title": path_title,
        "release_id": releases[1],
        "source_titles": titles,
        "source_urls": urls,
        "synthetic": True,
    }


fixture = _seed()
app = FastAPI(title="Disposable learning-path browser fixture")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:4174", "http://localhost:4174"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Learning-Fixture-Key"],
)
app.include_router(learning_paths.router)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "scope": "disposable-learning-path-fixture"}


@app.get("/__test/fixture")
def read_fixture(x_learning_fixture_key: str | None = Header(default=None)) -> dict:
    if x_learning_fixture_key != fixture_secret:
        raise HTTPException(404, "Not found")
    return fixture


@app.get("/__test/jwks")
def read_local_auth_jwks() -> JSONResponse:
    """Serve only the public local Auth keys mounted read-only at startup."""
    return JSONResponse(jwks_document, headers={"Cache-Control": "public, max-age=60"})


@app.post("/__test/withdraw")
def withdraw_fixture(x_learning_fixture_key: str | None = Header(default=None)) -> dict:
    if x_learning_fixture_key != fixture_secret:
        raise HTTPException(404, "Not found")
    EvidenceGovernanceStore(db).withdraw(fixture["release_id"], "synthetic browser withdrawal")
    return {"withdrawn": True}
