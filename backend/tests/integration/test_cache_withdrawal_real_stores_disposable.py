"""Cache withdrawal against a real canonical registry and a real Redis exact cache.

REAL: PostgreSQL 16 with the production migrations, PostgREST, the production RPCs
(register_evidence_source, approve/activate_source_release, withdraw_evidence_release), the
production ``services.cache.redis_adapter.RedisCacheAdapter`` on a disposable Redis, the production
``services.evidence_governance.resolve_active_candidates``, ``services.chat_evidence`` and
``CacheCheckStage``. Also real: the in-process ``hot_cache`` singleton.

FIXTURE: one synthetic document passage and a synthetic teacher id; the cached answer is written
directly with ``RedisCacheAdapter.put`` / ``hot_cache.put`` (what ``CacheUpdateStage`` would have
stored; the exact cache persists no route_metadata). The pipeline context is a bare ``PipelineContext``
with a stub container (guardrails pass-through, no semantic cache); no LLM, Qdrant or Memgraph.

NOT PROVEN: timed (video) first-person spans with ``verbatim=True`` citations, the full
``/api/chat`` route, the Qdrant/Memgraph projections, or hosted Supabase.

What each case pins: (1) governed posture + strict adapter OFF: a current citation is served from
Redis and from the hot cache (non-vacuous control); (2) strict adapter ON: the stage bypasses every
cache tier by design, so even a current entry is not served and Redis is never read; (3) after the
real withdrawal RPC the raw Redis entry still holds the quote (so only the fence can have stopped
it) yet neither mode serves it and ``citations_verdict`` says ``stale_or_withdrawn``.
"""

from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from postgrest import SyncPostgrestClient

from app import telemetry_db
from app.config import settings
from app.pipeline.stages.cache_stage import CacheCheckStage
from app.pipeline.stages.context import PipelineContext
from services.cache.redis_adapter import RedisCacheAdapter
from services.chat_evidence import STALE_OR_WITHDRAWN, citations_verdict
from services.evidence_governance import resolve_active_candidates
from services.hot_cache import hot_cache
from services.tenant_context import TenantContext

pytestmark = pytest.mark.skipif(
    os.getenv("EVIDENCE_REAL_STORE_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence Compose project (Postgres + PostgREST + Redis)",
)

REST_URL = "http://editorial-integration-rest:3000"
REDIS_URL = "redis://chat-redis:6379/15"
TENANT = "cache-wd-fixture"
CORPUS = "cache-wd-fixture"
TEACHER = "cache_wd_guru"
# A passage the shared-cache domain gate recognises as spiritual teaching.
QUESTION = "How do I find inner peace through meditation?"
TEXT = "This synthetic passage invites attention to the experience of quiet reflection."


class _CountingCache:
    """Real RedisCacheAdapter plus a read counter, to show strict mode never reads Redis."""

    def __init__(self, inner: RedisCacheAdapter) -> None:
        self.inner, self.reads = inner, 0

    def get(self, query: str, user_id: str | None = None):
        self.reads += 1
        return self.inner.get(query, user_id=user_id)


def _ctx(container, cache_key: str) -> PipelineContext:
    return PipelineContext(
        container=container,
        coordinator=SimpleNamespace(_check_vector_cache=AsyncMock(return_value=None)),
        request=SimpleNamespace(),
        user_msg=QUESTION,
        query_for_embedding=QUESTION,
        preferred_lang="en",
        cache_key=cache_key,
        user_id="anonymous",
        user={},
        chat_body_messages=[],
        state={},
    )


async def _register_active_evidence(db) -> tuple[str, str]:
    """Register, approve, license and activate one synthetic passage; return (release, evidence)."""
    source_id, evidence_id, reviewer = str(uuid4()), str(uuid4()), str(uuid4())
    uri = f"https://example.invalid/synthetic/{source_id}"
    checksum = hashlib.sha256(TEXT.encode()).hexdigest()
    release = (
        db.rpc(
            "register_evidence_source",
            {
                "p_corpus_id": CORPUS,
                "p_tenant_id": TENANT,
                "p_source_url": uri,
                "p_source_identity": source_id,
                "p_checksum": checksum,
                "p_spans": [
                    {
                        "evidence_id": evidence_id,
                        "source_id": source_id,
                        "source_type": "document",
                        "canonical_uri": uri,
                        "source_version": "1",
                        "original_text": TEXT,
                        "source_title": "Synthetic reflection",
                        "content_hash": checksum,
                        "tags": [],
                        "teacher_id": TEACHER,
                    }
                ],
            },
        )
        .execute()
        .data
    )
    db.rpc("approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}).execute()
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic test fixture"}
    ).eq("id", release).execute()
    db.rpc("activate_source_release", {"p_release_id": release}).execute()
    db.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": evidence_id,
            "tenant_id": TENANT,
            "teacher_id": TEACHER,
            "reviewer_id": reviewer,
            "evidence_ref": "synthetic speaker attribution",
        }
    ).execute()
    return release, evidence_id


async def _citation_from_registry(evidence_id: str) -> dict:
    """Build the citation the way the serving path stamps it, from the live registry record."""
    records = await resolve_active_candidates(
        [evidence_id], tenant_id=TENANT, corpus_id=CORPUS, require_explicit_scope=True
    )
    rec = records[evidence_id]
    return {
        "evidence_id": rec.evidence_id,
        "source_id": rec.source_id,
        "source_url": rec.source_url,
        "source_version": rec.source_version,
        "content_hash": rec.content_hash,
        "teacher_id": rec.teacher_id,
        "speaker_verified": rec.speaker_verified,
        "tenant_id": TENANT,
        "corpus_id": CORPUS,
        "text_snippet": TEXT,
    }


@pytest.mark.asyncio
async def test_withdrawn_evidence_is_not_served_from_cache(monkeypatch):
    hot_cache.clear()
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)  # governed posture
    monkeypatch.setattr(settings, "default_corpus_id", CORPUS)
    monkeypatch.setattr(settings, "hybrid_search_enabled", False)  # no vector tier
    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", False)
    exact = RedisCacheAdapter(REDIS_URL, mode="fail_closed")
    suffix = uuid4().hex
    exact_key, hot_key = f"exact-{suffix}", f"hot-{suffix}"

    with SyncPostgrestClient(REST_URL) as db, TenantContext.scope(TENANT):
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        release, evidence_id = await _register_active_evidence(db)
        citation = await _citation_from_registry(evidence_id)
        assert await citations_verdict([citation], tenant_id=TENANT, corpus_id=CORPUS) == "current"

        exact.put(exact_key, TEXT, "QUERY", [citation])
        hot_cache.put(hot_key, TEXT, [citation], ttl=300.0, intent="QUERY")
        counting = _CountingCache(exact)
        container = SimpleNamespace(
            exact_cache=counting,
            semantic_cache=None,
            guardrails=SimpleNamespace(
                check_output=AsyncMock(return_value={"blocked": False, "moderated_response": TEXT})
            ),
        )

        async def check(key: str, *, strict: bool):
            monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", strict)
            ctx = _ctx(container, key)
            return await CacheCheckStage().run(ctx), ctx

        # 1. Control: current evidence, strict OFF -> both tiers serve the cached quote.
        for key in (exact_key, hot_key):
            result, _ = await check(key, strict=False)
            assert result is not None and result.cache_hit is True, key
            assert result.final_answer == TEXT
            assert [c["evidence_id"] for c in result.citations] == [evidence_id]

        # 2. Strict ON: caches are bypassed by design, even for a current entry, and Redis is
        # never consulted (reads counted), so strict mode cannot replay a quote at all.
        reads_before = counting.reads
        for key in (exact_key, hot_key):
            result, ctx = await check(key, strict=True)
            assert result is None
            assert ctx.route_metadata["cache_policy"] == "canonical_adapter_bypass"
        assert counting.reads == reads_before

        # 3. Withdraw through the real RPC. The cached entries are deliberately left in place.
        db.rpc(
            "withdraw_evidence_release",
            {"p_release_id": release, "p_reason": "Synthetic source withdrawn"},
        ).execute()
        raw = exact._redis.get(exact._make_key(exact_key))
        assert raw is not None and TEXT in raw, "precondition: the quote is still stored in Redis"
        assert hot_cache.get(hot_key) is not None, "precondition: quote still in the hot cache"

        for strict in (False, True):
            monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", strict)
            assert (
                await citations_verdict([citation], tenant_id=TENANT, corpus_id=CORPUS)
                == STALE_OR_WITHDRAWN
            ), f"strict={strict}"
            for key in (exact_key, hot_key):
                result, _ = await check(key, strict=strict)
                assert result is None, f"withdrawn quote served (strict={strict}, key={key})"

    exact._redis.delete(exact._make_key(exact_key))
    hot_cache.clear()
