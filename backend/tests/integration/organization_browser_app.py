"""Disposable organization browser fixture; real routers and PostgREST persistence."""

import asyncio
import json
import os
import time
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from postgrest import SyncPostgrestClient

from app import telemetry_db
from app.api import editorial, organizations
from app.dependencies import get_container_async
from services.auth_service import SupabaseAuthStrategy
from services.editorial.editorial_service import EditorialIntelligenceService
from services.editorial.editorial_store import SupabaseEditorialStore

if (
    os.environ.get("ORGANIZATION_BROWSER_DISPOSABLE") != "1"
    or os.environ.get("ORG_REST_URL") != "http://rest:3000"
):
    raise RuntimeError("Only the disposable organization stack is supported")
with open("/run/organization-jwks.json", encoding="utf-8") as jwks_file:
    jwks = json.load(jwks_file)
keys = jwks.get("keys") if isinstance(jwks, dict) else None
private_members = {"d", "p", "q", "dp", "dq", "qi", "k"}
if (
    not isinstance(keys, list)
    or not keys
    or any(not isinstance(key, dict) or private_members.intersection(key) for key in keys)
):
    raise RuntimeError("Only a nonempty public JWKS may be mounted")

for attempt in range(60):
    try:
        httpx.get("http://rest:3000/", timeout=1).raise_for_status()
        break
    except httpx.HTTPError:
        if attempt == 59:
            raise RuntimeError("Disposable PostgREST did not become ready")
        time.sleep(1)

db = SyncPostgrestClient("http://rest:3000")
telemetry_db._get_client = lambda: db


# Isolated fixture substitution: verify admin role from fixture-owned DB, while
# the real auth bridge still validates each local Auth JWT and AAL2.
async def fixture_admin_role(self, user_id, jwt_token=None):
    result = await asyncio.to_thread(
        lambda: db.table("fixture_admins").select("user_id").eq("user_id", user_id).execute()
    )
    return bool(result.data)


SupabaseAuthStrategy._check_admin_role = fixture_admin_role
app = FastAPI()


@app.get("/__test/jwks")
def public_jwks():
    return JSONResponse(jwks)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:4176"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Organization-ID", "X-Fixture-Key"],
)
service = EditorialIntelligenceService(search_fn=lambda *_: [], store=SupabaseEditorialStore(db))
editorial._EDITORIAL_SINGLETON = service
app.dependency_overrides[get_container_async] = lambda: SimpleNamespace()
app.include_router(editorial.router)
app.include_router(organizations.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/__fixture/seed/{user_id}")
def seed(user_id: str, can_write: bool = False, x_fixture_key: str = Header(default="")):
    from uuid import UUID

    if x_fixture_key != "disposable-org-browser-only":
        raise HTTPException(404)
    user = str(UUID(user_id))
    db.rpc("fixture_seed_organization", {"p_user": user, "p_can_write": can_write}).execute()
    return {"user_id": user}


@app.post("/__fixture/revoke/{user_id}")
def revoke(user_id: str, x_fixture_key: str = Header(default="")):
    from uuid import UUID

    if x_fixture_key != "disposable-org-browser-only":
        raise HTTPException(404)
    db.rpc("fixture_revoke_organization", {"p_user": str(UUID(user_id))}).execute()
    return {"revoked": True}
