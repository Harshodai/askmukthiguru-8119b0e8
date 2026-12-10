"""Qdrant + Redis semantic cache adapter."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Optional

from qdrant_client import QdrantClient
from qdrant_client.http.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointIdsList,
    PointStruct,
    VectorParams,
)

from app.config import settings
from domain.ports.cache_port import ICacheRepository
from rag.corpus_scope import CorpusScope
from services.cache.constants import _CACHE_TTL
from services.cache.exceptions import CacheInitializationError
from services.embedding_service import EmbeddingService
from services.tenant_context import TenantContext

logger = logging.getLogger(__name__)


class SemanticCacheAdapter(ICacheRepository):
    """
    Semantic response cache using Qdrant for vector similarity and Redis for TTL payload storage.

    Init modes:
      - best_effort (default): try Qdrant + Redis, disable semantic caching on failure.
      - fail_closed: raise CacheInitializationError if Redis or Qdrant is unavailable.
        Use this when semantic caching is required for correctness.
    """

    def __init__(
        self,
        embedding_service: EmbeddingService,
        qdrant_url: str = None,
        qdrant_path: str = None,
        redis_url: str = None,
        ttl: int = None,
        mode: str = "best_effort",
    ) -> None:
        import redis

        self._embedder = embedding_service
        self._ttl = ttl if ttl is not None else getattr(settings, "semantic_cache_ttl", _CACHE_TTL)
        self._collection = f"mukthi_semantic_cache_{settings.embedding_dimension}d"
        self._threshold = getattr(settings, "semantic_cache_similarity", 0.92)
        self._hits = 0
        self._misses = 0
        self._redis = None
        self._qdrant = None
        self._available = False
        self._mode = mode

        try:
            self._redis = redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
                retry_on_timeout=True,
            )
            if qdrant_path:
                self._qdrant = QdrantClient(path=qdrant_path)
            else:
                self._qdrant = QdrantClient(
                    url=qdrant_url,
                    api_key=getattr(settings, "qdrant_api_key", "") or None,
                    check_compatibility=False,
                    timeout=60.0,
                )
            self._init_collection()
            self._available = True
        except Exception as e:
            if mode == "fail_closed":
                raise CacheInitializationError(
                    f"Semantic cache is required but unavailable (mode={mode}, qdrant={qdrant_url or qdrant_path}, redis={redis_url}): {e}"
                ) from e
            logger.warning(f"SemanticCacheAdapter init failed: {e}. Semantic caching disabled.")
            self._redis = None
            self._qdrant = None

    @property
    def mode(self) -> str:
        return self._mode

    def health_check(self) -> bool:
        """Verify Qdrant and Redis connections are alive."""
        if not self._available or self._qdrant is None or self._redis is None:
            return False
        try:
            qdrant_ok = self._qdrant.get_collections() is not None
            redis_ok = self._redis.ping()
            return qdrant_ok and redis_ok
        except Exception:
            return False

    def _init_collection(self):
        try:
            collections = [c.name for c in self._qdrant.get_collections().collections]
            if self._collection not in collections:
                self._qdrant.create_collection(
                    collection_name=self._collection,
                    vectors_config=VectorParams(
                        size=settings.embedding_dimension,
                        distance=Distance.COSINE,
                    ),
                )
                logger.info(f"Created semantic cache collection: {self._collection}")
        except Exception as e:
            logger.warning(f"Semantic cache collection init issue: {e}")

    def _scope(self) -> CorpusScope:
        return CorpusScope(
            tenant_id=TenantContext.get() or "default", corpus_id=settings.default_corpus_id
        )

    @staticmethod
    def _redis_key(scope: CorpusScope, point_id: str) -> str:
        teacher = scope.teacher_id or "all"
        return f"mukthiguru:semcache:{scope.tenant_id}:{scope.corpus_id}:{teacher}:{point_id}"

    def _make_id(self, query: str, scope: CorpusScope | None = None) -> str:
        """Deterministic identity bound to tenant, corpus, teacher, and query."""
        scope = scope or self._scope()
        normalized = "|".join(
            [scope.tenant_id, scope.corpus_id, scope.teacher_id or "", query.strip().lower()]
        )
        namespace = uuid.UUID("6ba7b811-9dad-11d1-80b4-00c04fd430c8")
        return str(uuid.uuid5(namespace, normalized))

    @staticmethod
    def _point_ids(point_id: str):
        """Build a Qdrant points selector for a single point id.

        Kept as a small static helper so external invalidation paths do not
        need to import qdrant models directly.
        """
        from qdrant_client.http.models import PointIdsList

        return PointIdsList(points=[point_id])

    def _report_hit_ratio(self) -> None:
        total = self._hits + self._misses
        if not total:
            return
        try:
            from app.metrics import set_cache_hit_ratio

            set_cache_hit_ratio("semantic", self._hits / total)
        except Exception:
            pass

    def get(self, query: str, threshold: Optional[float] = None) -> Optional[dict]:
        """Look up a cached response semantically."""
        # Split language prefix if present, and embed using encode_single_full
        parts = query.split(":", 1)
        if len(parts) == 2 and len(parts[0]) <= 5:
            lang, raw_query = parts[0], parts[1]
        else:
            lang, raw_query = "en", query

        scope = self._scope()
        emb_dict = self._embedder.encode_single_full(raw_query)
        emb = emb_dict["dense"]

        target_threshold = threshold if threshold is not None else self._threshold
        try:
            # Search Qdrant
            results = self._qdrant.query_points(
                collection_name=self._collection,
                query=emb,
                limit=1,
                score_threshold=target_threshold,
                query_filter=Filter(
                    must=[
                        FieldCondition(key="tenant_id", match=MatchValue(value=scope.tenant_id)),
                        FieldCondition(key="corpus_id", match=MatchValue(value=scope.corpus_id)),
                    ]
                ),
            ).points

            if results:
                hit = results[0]
                point_id = hit.id

                # Fetch payload from Redis (using the point_id as key)
                redis_key = self._redis_key(scope, str(point_id))
                payload_str = self._redis.get(redis_key)

                if payload_str:
                    cached = json.loads(payload_str)
                    cached_lang = cached.get("language", "en")
                    if cached_lang != lang:
                        logger.info(
                            f"Semantic Cache language mismatch: cached={cached_lang}, requested={lang}. Treating as miss."
                        )
                    else:
                        self._hits += 1
                        self._report_hit_ratio()
                        logger.info(
                            f"Semantic Cache HIT (score={hit.score:.3f}, lang={lang}, hits={self._hits}, misses={self._misses})"
                        )
                        return cached
                else:
                    # Redis TTL expired but the Qdrant vector was never
                    # deleted -- it would otherwise sit in the collection
                    # forever (no TTL support on the Qdrant side), degrading
                    # HNSW search quality as dead points accumulate. Clean up
                    # the one we just found; tasks/cache_maintenance_tasks.py
                    # sweeps the rest (entries nobody re-queries would never
                    # hit this reactive path).
                    try:
                        self._qdrant.delete(
                            collection_name=self._collection, points_selector=[point_id]
                        )
                    except Exception as del_err:
                        logger.warning(f"Semantic cache stale-point cleanup failed: {del_err}")
        except Exception as e:
            logger.error(f"Semantic cache get error: {e}")

        self._misses += 1
        self._report_hit_ratio()
        return None

    def put(
        self,
        query: str,
        response: str,
        intent: str,
        citations: list[str],
        meditation_step: int = 0,
        version_scope: str = "",
    ) -> None:
        """Store a response semantically."""
        scope = self._scope()
        point_id = self._make_id(query, scope)

        parts = query.split(":", 1)
        if len(parts) == 2 and len(parts[0]) <= 5:
            lang, raw_query = parts[0], parts[1]
        else:
            lang, raw_query = "en", query

        emb_dict = self._embedder.encode_single_full(raw_query)
        emb = emb_dict["dense"]

        payload = {
            "response": response,
            "intent": intent,
            "citations": citations,
            "meditation_step": meditation_step,
            "cached_at": time.time(),
            "language": lang,
            # Release/ontology/collection fingerprint: the reader compares it so
            # an entry written under version N is a miss under N+1.
            "version_scope": version_scope,
        }

        try:
            # Upsert vector to Qdrant (payload is minimal, just original query for debugging)
            self._qdrant.upsert(
                collection_name=self._collection,
                points=[
                    PointStruct(
                        id=point_id,
                        vector=emb,
                        payload={
                            "query": query,
                            "tenant_id": scope.tenant_id,
                            "corpus_id": scope.corpus_id,
                            "teacher_id": scope.teacher_id,
                            # Mirrors the Redis payload's cached_at -- the
                            # scheduled sweep (tasks/cache_maintenance_tasks.py)
                            # needs an age it can filter on without touching
                            # Redis, since the whole point is to catch entries
                            # whose Redis key is already gone.
                            "cached_at": payload["cached_at"],
                        },
                    )
                ],
            )

            # Save actual response payload to Redis with TTL
            redis_key = self._redis_key(scope, point_id)
            self._redis.setex(redis_key, self._ttl, json.dumps(payload))
        except Exception as e:
            logger.error(f"Semantic cache put error: {e}")

    def invalidate_all(self) -> None:
        """Clear the semantic cache."""
        try:
            self._qdrant.delete_collection(self._collection)
            self._init_collection()

            # Clear Redis keys
            tenant_id = TenantContext.get()
            pipe = self._redis.pipeline()
            count = 0
            for key in self._redis.scan_iter(match=f"mukthiguru:semcache:{tenant_id}:*"):
                pipe.delete(key)
                count += 1
            pipe.execute()
            logger.info(f"Semantic Cache invalidated ({count} entries cleared)")
        except Exception as e:
            logger.error(f"Semantic cache invalidation error: {e}")

    def invalidate_by_query(self, query_text: str, timeout: float | None = None) -> bool:
        """Invalidate a single cache entry identified by its query text.

        Handles Qdrant point deletion and Redis key deletion using the
        adapter's own private state and key format.  Returns ``True`` when
        the entry existed and was removed, ``False`` otherwise.

        When *timeout* is provided a temporary short-timeout Qdrant client
        is used for the delete so the operation is independently bounded.
        """
        if not self._available or self._qdrant is None:
            return False
        try:
            scope = self._scope()
            point_id = self._make_id(query_text, scope)
            qdrant = self._qdrant
            if timeout is not None:
                qdrant = QdrantClient(
                    url=settings.qdrant_url,
                    api_key=getattr(settings, "qdrant_api_key", "") or None,
                    timeout=timeout,
                    check_compatibility=False,
                )
            qdrant.delete(
                collection_name=self._collection,
                points_selector=self._point_ids(point_id),
            )
            redis_key = self._redis_key(scope, point_id)
            self._redis.delete(redis_key)
            logger.info("Invalidated semantic cache entry for query (point_id=%s)", point_id)
            return True
        except Exception as e:
            logger.warning("Semantic cache invalidation by query failed: %s", e)
            return False

    @property
    def is_available(self) -> bool:
        return self._available

    def invalidate_by_embedding(
        self,
        new_embedding: list[float],
        similarity_threshold: float = 0.85,
        user_id: str = "",
        tenant_id: str = "default",
    ) -> int:
        """
        Invalidate cache entries whose embeddings are similar to the new content.
        Used after ingestion to prevent serving stale answers.

        Args:
            new_embedding: Embedding vector of newly ingested content
            similarity_threshold: Cosine similarity above which to invalidate
            user_id: Optional user ID for per-user cache
            tenant_id: Optional tenant ID for multi-tenancy

        Returns:
            Number of entries invalidated
        """
        if not self._available or self._qdrant is None:
            return 0

        try:
            # Search Qdrant for vectors similar to the new embedding
            results = self._qdrant.query_points(
                collection_name=self._collection,
                query=new_embedding,
                limit=100,  # Check up to 100 similar entries
                score_threshold=similarity_threshold,
            ).points

            if not results:
                return 0

            invalidated = 0
            for hit in results:
                point_id = hit.id
                # Delete from Qdrant
                self._qdrant.delete(
                    collection_name=self._collection,
                    points_selector=PointIdsList(points=[point_id]),
                )
                # Delete from Redis
                redis_key = f"mukthiguru:semcache:{tenant_id}:{point_id}"
                self._redis.delete(redis_key)
                invalidated += 1
                logger.debug(
                    f"Semantic cache: invalidated entry {point_id} (similarity={hit.score:.4f})"
                )

            if invalidated > 0:
                logger.info(
                    f"Semantic cache: invalidated {invalidated} entries by embedding similarity"
                )

            return invalidated

        except Exception as e:
            logger.warning(f"Semantic cache invalidation by embedding failed: {e}")
            return 0

    @property
    def stats(self) -> dict:
        total = self._hits + self._misses
        hit_rate = round(self._hits / total, 4) if total > 0 else 0.0
        return {
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": hit_rate,
            "hit_rate_display": f"{self._hits / total:.1%}" if total > 0 else "N/A",
            "threshold": self._threshold,
            "available": bool(self._available),
        }
