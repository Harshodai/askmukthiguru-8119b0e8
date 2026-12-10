from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import warnings
from typing import Any, Optional

# Suppress QdrantClient UserWarning when API key is used over internal Docker bridge (http://)
warnings.filterwarnings(
    "ignore", category=UserWarning, message=".*Api key is used with an insecure connection.*"
)

import httpx
from cachetools import TTLCache
from lightrag.lightrag import LightRAG
from lightrag.utils import EmbeddingFunc
from tenacity import retry, stop_after_attempt, wait_exponential

from app.config import settings
from app.log_safe import q_tag
from services.circuit_breaker import (
    CircuitBreakerConfig,
    DefaultCircuitBreaker,
    get_circuit_breaker_registry,
)

# Fixed enum for LightRAG entity-type extraction. Without this, LightRAG falls
# back to its own generic DEFAULT_ENTITY_TYPES (Person/Creature/NaturalObject/...)
# which don't fit a spiritual-teaching corpus, and the LLM occasionally invents
# ad-hoc types outside even that list (e.g. "homophones", "punctuation").
SPIRITUAL_ENTITY_TYPES = [
    "Teacher",
    "Concept",
    "Practice",
    "Event",
    "Organization",
    "Location",
    "Other",
]

# Canonical teacher mappings: maps surface forms / aliases to the canonical :Teacher entity
TEACHER_CANONICAL_MAP: dict[str, str] = {
    # Sri Amma Bhagavan
    "sri bhagavan": "Sri Amma Bhagavan",
    "kalki bhagavan": "Sri Amma Bhagavan",
    "bhagavan": "Sri Amma Bhagavan",
    "bhagwan": "Sri Amma Bhagavan",
    "sri kalki bhagavan": "Sri Amma Bhagavan",
    "kalki": "Sri Amma Bhagavan",
    "amma bhagavan": "Sri Amma Bhagavan",
    "amma_bhagavan": "Sri Amma Bhagavan",
    "sri amma bhagavan": "Sri Amma Bhagavan",
    "sri amma": "Sri Amma Bhagavan",
    "amma": "Sri Amma Bhagavan",
    "kalki avatar": "Sri Amma Bhagavan",
    "ammabhagavan": "Sri Amma Bhagavan",
    "bhagvan": "Sri Amma Bhagavan",
    # Sri Preethaji
    "preethaji": "Sri Preethaji",
    "preetha ji": "Sri Preethaji",
    "sri preethaji": "Sri Preethaji",
    "shri preethaji": "Sri Preethaji",
    "sri sri preethaji": "Sri Preethaji",
    "preetha": "Sri Preethaji",
    "sreepreethaji": "Sri Preethaji",
    "acharya preethaji": "Sri Preethaji",
    # Sri Krishnaji
    "krishnaji": "Sri Krishnaji",
    "krishna ji": "Sri Krishnaji",
    "sri krishnaji": "Sri Krishnaji",
    "shri krishnaji": "Sri Krishnaji",
    "sri sri krishnaji": "Sri Krishnaji",
    "krishna": "Sri Krishnaji",
    "sreekrishnaji": "Sri Krishnaji",
    "acharya krishnaji": "Sri Krishnaji",
    # Sadhguru (recognized external)
    "sadhguru": "Sadhguru",
    "jaggi vasudev": "Sadhguru",
    "jaggi": "Sadhguru",
    "sadhguru jaggi vasudev": "Sadhguru",
    # Prabhupada / ISKCON
    "prabhupada": "Srila Prabhupada",
    "swami prabhupada": "Srila Prabhupada",
    "srila prabhupada": "Srila Prabhupada",
    "bhaktivedanta": "Srila Prabhupada",
}

CONCEPT_CANONICAL_MAP: dict[str, str] = {
    "beautiful state": "Beautiful State",
    "the beautiful state": "Beautiful State",
    "blissful state": "Beautiful State",
    "state of bliss": "Beautiful State",
    "beautiful_state": "Beautiful State",
    "suffering state": "Suffering State",
    "the suffering state": "Suffering State",
    "state of suffering": "Suffering State",
    "suffering_state": "Suffering State",
    "four sacred secrets": "Four Sacred Secrets",
    "4 sacred secrets": "Four Sacred Secrets",
    "the four sacred secrets": "Four Sacred Secrets",
    "the four secrets": "Four Sacred Secrets",
    "sacred secrets": "Four Sacred Secrets",
    "soul sync": "Soul Sync",
    "soul sync meditation": "Soul Sync",
    "soul synchronization": "Soul Sync",
    "serene mind": "Serene Mind",
    "serene mind practice": "Serene Mind",
    "serene mind meditation": "Serene Mind",
    "deeksha": "Deeksha",
    "diksha": "Deeksha",
    "oneness blessing": "Deeksha",
    "divine blessing": "Deeksha",
    "ekam": "Ekam",
    "ekam world": "Ekam",
    "world centre for enlightenment": "Ekam",
    "world center for enlightenment": "Ekam",
    "o&o academy": "O&O Academy",
    "o and o academy": "O&O Academy",
    "oo academy": "O&O Academy",
    "aham": "Aham",
    "ahamkara": "Aham",
    "ahamkar": "Aham",
    "i-ness": "Aham",
    "sense of i": "Aham",
    "ego-self": "Aham",
}

ALL_CANONICAL_ALIASES: dict[str, str] = {**CONCEPT_CANONICAL_MAP, **TEACHER_CANONICAL_MAP}


def canonicalize_entity(name: str) -> str:
    """Resolve an entity name variation to its canonical form."""
    if not name:
        return ""
    clean = name.strip()
    return ALL_CANONICAL_ALIASES.get(clean.lower(), clean)


def canonicalize_query(query: str) -> str:
    """Canonicalize teacher and concept aliases in query text before graph retrieval.

    Substitutes recognized alias variations with their canonical form so graph traversals
    hit canonical nodes and unified ALIAS_OF neighborhoods.
    """
    if not query:
        return ""
    result = query
    # Sort aliases by length descending so longer phrases match first
    sorted_aliases = sorted(ALL_CANONICAL_ALIASES.keys(), key=len, reverse=True)
    for alias in sorted_aliases:
        # Require word boundaries for clean replacement
        pattern = r"\b" + re.escape(alias) + r"\b"
        canonical = ALL_CANONICAL_ALIASES[alias]
        result = re.sub(pattern, canonical, result, flags=re.IGNORECASE)
    return result


# Regex patterns for Dual-Level routing
_SPECIFIC_LOCAL_PATTERNS = re.compile(
    r"\b("
    r"define|definition of|meaning of|what did .* say|"
    r"exact quote|quote by|statement by|steps? (to|for|of)|how (do|to) (practice|do|perform)|"
    r"technique for|instructions? for|how many minutes|breath count|posture for|"
    r"mantra for|what happens during"
    r")\b",
    re.IGNORECASE,
)

_INTERROGATIVE_LOCAL_PATTERNS = re.compile(
    r"\b(who is|what is|what are)\b",
    re.IGNORECASE,
)

_GLOBAL_ROUTING_PATTERNS = re.compile(
    r"\b("
    r"overview|summarize|summary|broadly|synthesize|synthesis|main themes?|"
    r"core themes?|across (all|the) teachings|overall philosophy|holistic|"
    r"evolution of|thematic|macro perspective|big picture|general perspective|"
    r"philosophical framework|fundamental principles|interconnection between all"
    r")\b",
    re.IGNORECASE,
)


def determine_retrieval_mode(query: str, default: str = "hybrid") -> str:
    """Route query between 'local', 'global', and 'hybrid' retrieval modes.

    - 'local': entity/quote/technique definitions and specific attribute lookups.
    - 'global': broad multi-hop themes, holistic overviews, corpus summaries.
    - 'hybrid': balanced multi-concept queries connecting entities to macro themes.
    """
    if not query or not isinstance(query, str):
        return default

    q_clean = query.strip()
    is_specific_local = bool(_SPECIFIC_LOCAL_PATTERNS.search(q_clean))
    is_interrogative_local = bool(_INTERROGATIVE_LOCAL_PATTERNS.search(q_clean))
    is_global = bool(_GLOBAL_ROUTING_PATTERNS.search(q_clean))

    # If global themes are requested and no specific technique/quote steps requested -> global
    if is_global and not is_specific_local:
        return "global"

    # If specific local practice/quote/definition is requested and no global theme -> local
    if (is_specific_local or is_interrogative_local) and not is_global:
        return "local"

    # Both present or neither present (or balanced relational queries) -> hybrid
    return "hybrid"


logger = logging.getLogger(__name__)


def _cache_token_candidates(value_lower: str) -> set[str]:
    # ponytail: word-boundary tokens, not raw substrings — a cached value
    # containing "video_123.mp4" indexes as {"video_123", "mp4"} rather than
    # every substring. _invalidate_cache_for tokenizes source file paths the
    # same way, so lookups stay consistent. Slightly coarser than a full
    # substring scan; upgrade to n-grams if that coarseness ever causes a
    # missed invalidation in practice.
    return set(re.findall(r"[\w./-]+", value_lower))


def _query_cache_key(query: str, mode: str, only_need_context: bool) -> str:
    """Query-cache key scoped by release/ontology/collection and tenant (INT-09)."""
    from services.cache.version_scope import release_version_scope
    from services.tenant_context import TenantContext

    raw = f"{release_version_scope()}|{TenantContext.get()}|{query}:{mode}:{only_need_context}"
    return hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest()


class _IndexingTTLCache(TTLCache):
    """TTLCache that maintains a token -> cache_key reverse index, kept in
    sync with the cache's own lifecycle so it never outlives the entries it
    indexes.

    Single chokepoint on write (`__setitem__`, including plain
    `cache[key] = value`): updates `token_index` and the per-key
    `_key_tokens` map, so `_invalidate_cache_for` never needs a full linear
    scan of cache values. Single chokepoint on removal (`__delitem__`,
    which cachetools' TTL expiry and maxsize/LRU eviction both route
    through internally, same as an explicit `del cache[key]` or `.pop()`):
    removes exactly this key's tokens from `token_index` using
    `_key_tokens`, so the reverse index never grows past what the live
    cache actually holds — previously it only grew, since expired/evicted
    keys' tokens were never cleaned up.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.token_index: dict[str, set[str]] = {}
        self._key_tokens: dict[str, set[str]] = {}

    def __setitem__(self, key, value):
        # Overwriting an existing key must drop its old tokens first, or a
        # token from the old value that isn't in the new value would leak.
        if key in self._key_tokens:
            self._remove_key_tokens(key)
        super().__setitem__(key, value)
        if isinstance(value, str):
            tokens = _cache_token_candidates(value.lower())
            if tokens:
                self._key_tokens[key] = tokens
                for token in tokens:
                    self.token_index.setdefault(token, set()).add(key)

    def __delitem__(self, key):
        self._remove_key_tokens(key)
        super().__delitem__(key)

    def expire(self, time=None):
        # cachetools.TTLCache.expire() removes expired entries via the base
        # Cache.__delitem__ directly (bound at class-definition time), bypassing
        # this subclass's __delitem__ override entirely — the actual root cause
        # of the original unbounded leak (TTL-expired keys never triggered any
        # cleanup hook). Clean up the returned expired pairs here instead.
        expired = super().expire(time)
        for key, _value in expired:
            self._remove_key_tokens(key)
        return expired

    def _remove_key_tokens(self, key) -> None:
        tokens = self._key_tokens.pop(key, None)
        if not tokens:
            return
        for token in tokens:
            keys = self.token_index.get(token)
            if keys is None:
                continue
            keys.discard(key)
            if not keys:
                del self.token_index[token]


_TRANSIENT_OPENROUTER_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


def _is_transient_openrouter_error(exc: BaseException) -> bool:
    """Return True only for OpenRouter failures worth a retry: network/timeout
    errors, rate limits (429), and retryable 5xx. Permanent failures (401 auth,
    400/422 validation, malformed responses) fall through immediately so the
    caller's default-LLM fallback runs without burning retry attempts."""
    if isinstance(exc, httpx.HTTPStatusError):
        response = getattr(exc, "response", None)
        return response is not None and response.status_code in _TRANSIENT_OPENROUTER_STATUSES
    return isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.RemoteProtocolError,
            ConnectionError,
            OSError,
            asyncio.TimeoutError,
        ),
    )


class LightRAGService:
    """
    Singleton service wrapper around LightRAG.
    Orchestrates graph-based extraction and retrieval using Neo4j and Qdrant.
    """

    _instance = None
    _instance_lock = threading.Lock()

    def __new__(cls):
        # P1-BE-2: the module-level singleton can be created concurrently from
        # several coroutines/threads on first touch. Guard creation with a
        # class-level lock (double-checked pattern) so __init__-side state
        # (the query cache) can never be split across two instances.
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
                    cls._instance.rag = None
        return cls._instance

    def __init__(self):
        # __new__ returns the same singleton instance on every call, but Python
        # still calls __init__ unconditionally after __new__ returns. `_initialized`
        # is a DIFFERENT flag, set by the async initialize() method once Neo4j/
        # LightRAG setup completes -- guarding construction with it meant every
        # LightRAGService() call before the first initialize() completed would
        # re-run this block, wiping the query cache and creating a fresh circuit
        # breaker (resetting failure counts/OPEN state). Use a dedicated
        # construction flag, and take _instance_lock for the check-and-setup so
        # concurrent first calls can't race on cache/circuit creation either.
        if getattr(self, "_constructed", False):
            return
        with type(self)._instance_lock:
            if getattr(self, "_constructed", False):
                return

            self._cache_ttl_seconds = 300  # 5 min TTL
            # ponytail: bounded TTL cache — a plain dict here never evicted expired
            # entries (only skipped them on read), so it grew by one entry per
            # unique query for the life of the process. maxsize caps worst case.
            self._query_cache: _IndexingTTLCache = _IndexingTTLCache(
                maxsize=1000, ttl=self._cache_ttl_seconds
            )
            # TTLCache is NOT thread-safe — concurrent asyncio tasks running in the
            # thread pool can race on read/write. An RLock serialises all cache
            # operations without deadlocking (RLock is reentrant).
            self._cache_lock = threading.RLock()
            # ponytail: token_index entries for TTL-expired cache keys linger
            # until that token is next invalidated — bounded by maxsize=2000
            # keys, harmless pop(default) misses. Prune on read if it matters.
            # Provider-agnostic circuit breaker — no dedicated CircuitBreakerProvider
            # entry for lightrag; from_provider() falls back to default thresholds.
            self._circuit = DefaultCircuitBreaker(CircuitBreakerConfig.from_provider("lightrag"))
            get_circuit_breaker_registry().register("lightrag", self._circuit)
            self._constructed = True

    async def initialize(self):
        if self._initialized:
            return

        logger.info("Initializing LightRAG Service (Neo4j Graph + Qdrant Vector)...")
        # Working directory for LightRAG internal states (e.g., pipeline completion files).
        # KNOWN GAP (production-audit finding lightrag-3): per-target isolation is
        # NOT implemented. This working_dir is a single fixed path regardless of
        # which Neo4j/Qdrant target is configured, so a doc already processed
        # against one target would be silently marked "done" and skipped if this
        # service is later pointed at a different target. The env var that WOULD
        # provide Qdrant-side isolation (QDRANT_WORKSPACE — read by lightrag's
        # QdrantVectorDBStorage.__post_init__) is intentionally not set here: this
        # environment's live collections (lightrag_vdb_entities_baai_bge_m3_1024d
        # etc.) were created WITHOUT a workspace prefix, so setting QDRANT_WORKSPACE
        # now would make LightRAG resolve a different (empty) collection name and
        # orphan the existing graph data — that requires a coordinated migration
        # (rename the live collections, or backfill under the new name), not a
        # drive-by env var change. Multi-target deployments need that migration
        # done first.
        working_dir = os.getenv("LIGHTRAG_WORKING_DIR", "data/lightrag")
        os.makedirs(working_dir, exist_ok=True)

        # Inject Graph Database Configuration (Memgraph & Neo4j compatible)
        os.environ["MEMGRAPH_URI"] = settings.neo4j_uri
        os.environ["MEMGRAPH_USERNAME"] = settings.neo4j_user or ""
        os.environ["MEMGRAPH_PASSWORD"] = settings.neo4j_password or ""
        os.environ["MEMGRAPH_DATABASE"] = "memgraph"

        os.environ["NEO4J_URI"] = settings.neo4j_uri
        os.environ["NEO4J_USERNAME"] = settings.neo4j_user
        os.environ["NEO4J_PASSWORD"] = settings.neo4j_password
        os.environ["NEO4J_MAX_CONNECTION_POOL_SIZE"] = str(settings.neo4j_max_connection_pool_size)
        os.environ["NEO4J_CONNECTION_TIMEOUT"] = str(settings.neo4j_connection_timeout_s)
        os.environ["NEO4J_CONNECTION_ACQUISITION_TIMEOUT"] = str(
            settings.neo4j_connection_acquisition_timeout_s
        )
        os.environ["NEO4J_MAX_TRANSACTION_RETRY_TIME"] = str(
            settings.neo4j_max_transaction_retry_time_s
        )
        os.environ["NEO4J_MAX_CONNECTION_LIFETIME"] = str(settings.neo4j_max_connection_lifetime_s)
        os.environ["NEO4J_KEEP_ALIVE"] = str(settings.neo4j_keep_alive).lower()

        # LightRAG Native Qdrant Configuration
        # NOTE: QDRANT_COLLECTION is not a variable lightrag's QdrantVectorDBStorage
        # reads (only QDRANT_URL/QDRANT_API_KEY/QDRANT_WORKSPACE are) — a prior
        # version of this code set it believing it provided per-target isolation;
        # it was dead code. See the working_dir comment above for why the actual
        # isolation mechanism (QDRANT_WORKSPACE) isn't safe to enable here yet.
        os.environ["QDRANT_URL"] = settings.qdrant_url
        if getattr(settings, "qdrant_api_key", ""):
            os.environ["QDRANT_API_KEY"] = settings.qdrant_api_key

        def sanitize_extraction_output(text: str) -> str:
            """Sanitize extraction to remove thinking blocks, clean up quotes, backslashes, and malformed types."""
            import re

            # Remove thinking blocks if any
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
            # Remove ```json wrapper if present
            text = re.sub(r"```json\s*", "", text)
            text = re.sub(r"\s*```", "", text)

            cleaned_lines = []
            for line in text.splitlines():
                line_str = line.strip()
                if not line_str:
                    cleaned_lines.append("")
                    continue

                # Match parenthesized tuples: ("field1", "field2", "field3", ...)
                if line_str.startswith("(") and line_str.endswith(")"):
                    # Find quoted values inside the tuple
                    fields = re.findall(
                        r'"([^"\\]*(?:\\.[^"\\]*)*)"|\'([^\'\\]*(?:\\.[^\'\\]*)*)\'', line_str
                    )
                    field_values = [f[0] or f[1] for f in fields]

                    if len(field_values) >= 3:
                        # Clean each field of literal double quotes and backslashes
                        for i in range(min(len(field_values), 3)):
                            val = field_values[i]
                            val = val.replace('"', "").replace("\\", "")

                            # Normalize entity_type (2nd field of a 3-field entity tuple)
                            if len(field_values) == 3 and i == 1:
                                val_clean = val.strip().upper()
                                if (
                                    not val_clean
                                    or len(val_clean) > 50
                                    or "INCORRECT" in val_clean
                                    or "DELIMITER" in val_clean
                                ):
                                    val_clean = "CONCEPT"
                                val = val_clean
                            field_values[i] = val

                        # Filter out contextual chunk injection header artifacts
                        ent_0_lower = field_values[0].strip().lower()
                        if (
                            ent_0_lower.startswith("context:")
                            or ent_0_lower.startswith("[context:")
                            or ent_0_lower == "context"
                        ):
                            continue

                        # Entity tuple (3 fields): canonicalize entity name and ensure Teacher type
                        if len(field_values) == 3:
                            canon_name = canonicalize_entity(field_values[0])
                            if canon_name != field_values[0]:
                                field_values[0] = canon_name
                                if ent_0_lower in TEACHER_CANONICAL_MAP:
                                    field_values[1] = "Teacher"

                        # Relationship tuple (4+ fields): canonicalize endpoints and drop context-header links
                        if len(field_values) >= 4:
                            ent_1_lower = field_values[1].strip().lower()
                            if (
                                ent_1_lower.startswith("context:")
                                or ent_1_lower.startswith("[context:")
                                or ent_1_lower == "context"
                            ):
                                continue
                            field_values[0] = canonicalize_entity(field_values[0])
                            field_values[1] = canonicalize_entity(field_values[1])

                        # Rebuild quoted fields
                        quoted_fields = [f'"{f}"' for f in field_values]

                        # If relationship tuple (4+ fields), preserve weight as number
                        if len(field_values) >= 4:
                            weight_part = line_str.split(",")[-1].strip(" )\"'")
                            try:
                                weight = float(weight_part)
                                quoted_fields[-1] = str(weight)
                            except ValueError:
                                pass

                        cleaned_lines.append(f"({', '.join(quoted_fields)})")
                    else:
                        if len(line_str) > 100:
                            cleaned_lines.append(line_str.strip("()"))
                        else:
                            cleaned_lines.append(line_str)
                else:
                    if "incorrect" in line_str.lower() or "delimiter" in line_str.lower():
                        continue
                    cleaned_lines.append(line_str)

            return "\n".join(cleaned_lines).strip()

        # Dynamically bridge our main generative LLM to LightRAG
        # We use a fast, non-reasoning classifier model for LightRAG's internal operations.
        # This keeps graph extraction, summaries, and keyword search fast and clean.

        async def llm_func(prompt, system_prompt=None, history_messages=None, **kwargs) -> str:
            from app.dependencies import get_container

            if history_messages is None:
                history_messages = []
            container = get_container()
            from app.container import get_llm_provider

            _llm = get_llm_provider(container)
            if _llm is None:
                logger.warning("LLM service not ready in container")
                return ""

            # Format history (lightrag provides dicts like {"role": "user", "content": "..."})
            context = ""
            for msg in history_messages:
                if isinstance(msg, dict):
                    context += f"\n{msg.get('role', 'user')}: {msg.get('content', '')}"
                elif isinstance(msg, str):
                    context += f"\n{msg}"
                else:
                    context += f"\n{str(msg)}"

            sys_prompt_str = system_prompt or ""
            prompt_str = prompt or ""
            is_extraction = (
                "Knowledge Graph" in sys_prompt_str
                or "entity" in sys_prompt_str
                or "relation" in sys_prompt_str
                or "Extract entities" in prompt_str
                or "Data to be Processed" in prompt_str
                or kwargs.get("keyword_extraction", False)
                or "keyword" in prompt_str.lower()
                or "keyword" in sys_prompt_str.lower()
            )

            # Route ALL LightRAG internal LLM tasks to a fast non-reasoning model.
            # Prevents reasoning model runaway (15+ KB thinking traces, 15-30s latency)
            # from blocking LightRAG keyword extraction and defeating the anti-hallucination pipeline.
            openrouter = getattr(container, "openrouter", None)
            sarvam = getattr(container, "sarvam_cloud", None) or getattr(container, "sarvam", None)
            provider = settings.llm_provider.lower()

            response = ""
            if provider in ("sarvam", "sarvam_cloud") and (
                sarvam or getattr(settings, "sarvam_api_key", None)
            ):
                if not sarvam:
                    from services.sarvam_service import SarvamCloudService

                    sarvam = SarvamCloudService()
                kwargs["model"] = settings.sarvam_cloud_model
                kwargs["max_tokens"] = min(kwargs.get("max_tokens", 2048), 2048)
                kwargs["reasoning_effort"] = "none"

                if is_extraction:
                    kwargs["is_structured"] = True
                    kwargs["operation"] = "extraction"
                    logger.info(
                        f"LightRAG: Routing extraction/keyword task to Sarvam ({settings.sarvam_cloud_model})"
                    )
                elif (
                    "summary" in sys_prompt_str.lower()
                    or "merge" in sys_prompt_str.lower()
                    or "summary" in prompt_str.lower()
                    or "merge" in prompt_str.lower()
                ):
                    kwargs["is_structured"] = True
                    kwargs["operation"] = "summarize"
                    logger.info(
                        f"LightRAG: Routing summarization task to Sarvam ({settings.sarvam_cloud_model})"
                    )
                else:
                    logger.info(
                        f"LightRAG: Routing generic query task to Sarvam ({settings.sarvam_cloud_model})"
                    )

                try:
                    response = await sarvam.generate(
                        system_prompt=system_prompt or "You are a helpful assistant.",
                        user_prompt=prompt,
                        context=context,
                        **kwargs,
                    )
                except Exception as e:
                    logger.warning(f"LightRAG: Sarvam task failed ({e}), falling back")
                    response = ""
            elif (
                openrouter
                and getattr(settings, "openrouter_api_key", None)
                and provider not in ("sarvam", "sarvam_cloud")
            ):
                kwargs["model"] = settings.openrouter_classify_model
                kwargs["max_tokens"] = min(kwargs.get("max_tokens", 2048), 2048)

                if is_extraction:
                    kwargs["is_structured"] = True
                    kwargs["operation"] = "extraction"
                    logger.info(
                        f"LightRAG: Routing extraction/keyword task to OpenRouter ({settings.openrouter_classify_model})"
                    )
                elif (
                    "summary" in sys_prompt_str.lower()
                    or "merge" in sys_prompt_str.lower()
                    or "summary" in prompt_str.lower()
                    or "merge" in prompt_str.lower()
                ):
                    kwargs["is_structured"] = True
                    kwargs["operation"] = "summarize"
                    logger.info(
                        f"LightRAG: Routing summarization task to OpenRouter ({settings.openrouter_classify_model})"
                    )
                else:
                    logger.info(
                        f"LightRAG: Routing generic query task to OpenRouter ({settings.openrouter_classify_model})"
                    )

                try:
                    from tenacity import (
                        before_sleep_log,
                        retry,
                        retry_if_exception,
                        stop_after_attempt,
                        wait_exponential,
                    )

                    @retry(
                        stop=stop_after_attempt(3),
                        wait=wait_exponential(multiplier=1, min=2, max=30),
                        retry=retry_if_exception(_is_transient_openrouter_error),
                        before_sleep=before_sleep_log(logger, logging.WARNING),
                        reraise=True,
                    )
                    async def _openrouter_with_retry():
                        return await openrouter.generate(
                            system_prompt=system_prompt or "You are a helpful assistant.",
                            user_prompt=prompt,
                            context=context,
                            **kwargs,
                        )

                    response = await _openrouter_with_retry()
                except Exception as e:
                    logger.warning(
                        f"LightRAG: OpenRouter task failed after retries ({e}), falling back to default LLM"
                    )
                    response = ""

            if not response:
                provider = settings.llm_provider.lower()

                # For Sarvam Cloud, use Sarvam with reasoning_effort=none
                if provider in ("sarvam", "sarvam_cloud"):
                    kwargs["model"] = settings.sarvam_cloud_model
                    kwargs["max_tokens"] = min(kwargs.get("max_tokens", 2048), 2048)
                    kwargs["reasoning_effort"] = "none"

                    sarvam_svc = getattr(container, "sarvam_cloud", None) or getattr(
                        container, "sarvam", None
                    )
                    if not sarvam_svc:
                        from services.sarvam_service import SarvamCloudService

                        sarvam_svc = SarvamCloudService()

                    response = await sarvam_svc.generate(
                        system_prompt=system_prompt or "You are a helpful assistant.",
                        user_prompt=prompt,
                        context=context,
                        **kwargs,
                    )

                # For OpenRouter, use _generate_fast (which uses classify model internally)
                elif provider == "openrouter":
                    response = await container.openrouter._generate_fast(
                        system_prompt=system_prompt or "You are a helpful assistant.",
                        user_prompt=prompt,
                        context=context,
                        timeout=25,
                        max_retries=2,
                        **kwargs,
                    )

                # For Ollama and other providers, use _generate_fast
                else:
                    # Force the fast classification model for ALL LightRAG internals.
                    # timeout=25 gives 3× headroom over typical 5-8s fast-model calls.
                    response = await _llm._generate_fast(
                        system_prompt=system_prompt or "You are a helpful assistant.",
                        user_prompt=prompt,
                        context=context,
                        timeout=25,
                        max_retries=2,
                        **kwargs,
                    )

            if is_extraction and isinstance(response, str):
                response = sanitize_extraction_output(response)

            return response

        # Use our local BGE-M3 model already loaded in memory instead of calling Ollama API
        import asyncio

        import numpy as np

        async def embed_func(texts: list[str]) -> np.ndarray:
            from app.dependencies import get_container

            container = get_container()
            if container.embedding is None:
                logger.warning("Embedding service not ready in container")
                return np.zeros((len(texts), settings.embedding_dimension))
            # encode_batch returns {'dense': list[list[float]], 'sparse': ...}
            # LightRAG requires a numpy array. Run in thread pool to avoid blocking event loop.
            batch_result = await asyncio.to_thread(container.embedding.encode_batch, texts)
            dense_vectors = batch_result["dense"]
            return np.array(dense_vectors)

        embedding_func = EmbeddingFunc(
            embedding_dim=settings.embedding_dimension,
            max_token_size=8192,
            func=embed_func,
            model_name=settings.embedding_model,
        )

        # Pre-flight: Verify Graph Database (Memgraph/Neo4j) is reachable before attempting LightRAG construction
        # NOTE: verify_connectivity() is synchronous — must run in thread to avoid blocking event loop
        def _check_graph_db():
            from neo4j import GraphDatabase

            auth = (
                (settings.neo4j_user, settings.neo4j_password) if settings.neo4j_password else None
            )
            driver = GraphDatabase.driver(
                settings.neo4j_uri,
                auth=auth,
                max_connection_pool_size=settings.neo4j_max_connection_pool_size,
                connection_timeout=settings.neo4j_connection_timeout_s,
                connection_acquisition_timeout=settings.neo4j_connection_acquisition_timeout_s,
                max_transaction_retry_time=settings.neo4j_max_transaction_retry_time_s,
                max_connection_lifetime=settings.neo4j_max_connection_lifetime_s,
                keep_alive=settings.neo4j_keep_alive,
            )
            driver.verify_connectivity()
            driver.close()

        try:
            await asyncio.to_thread(_check_graph_db)
            logger.info("Graph Database connectivity verified (Bolt port 7687).")
        except Exception as e:
            logger.error(
                f"❌ Graph Database unreachable: {e}. GraphRAG requires graph connectivity. Halting startup."
            )
            raise RuntimeError(f"Graph database connection failed: {e}") from e

        graph_backend = getattr(settings, "lightrag_graph_storage", "MemgraphStorage")
        logger.info(f"Initializing LightRAG with graph_storage={graph_backend}")

        @retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=1, min=2, max=10))
        def _create_lightrag():
            return LightRAG(
                working_dir=working_dir,
                llm_model_func=llm_func,
                embedding_func=embedding_func,
                graph_storage=graph_backend,
                vector_storage="QdrantVectorDBStorage",
                chunk_token_size=settings.rag_chunk_size,
                embedding_func_max_async=8,
                llm_model_max_async=4,
                max_parallel_insert=4,
                addon_params={
                    "language": "English",
                    "entity_types": SPIRITUAL_ENTITY_TYPES,
                },
            )

        try:
            self.rag = _create_lightrag()

            # TENANT STAMPING GAP (corrected 2026-09-13, backfill applied):
            # LightRAG writes graph edges via its internal Neo4JStorage adapter,
            # which has no concept of our tenant_id / corpus_id fields. Every edge
            # LightRAG creates will therefore lack tenant_id and rely on the
            # coalesce(r.tenant_id, 'oneness') fallback at query time.
            # With a second tenant this becomes a silent cross-tenant leak.
            #
            # Forward remediation: run after EVERY ingestion call that uses this
            # service's ainsert() path:
            #
            #   python3 -m scripts.ops.backfill_edge_tenant_id --apply
            #
            # The script is idempotent (WHERE r.tenant_id IS NULL) and stamps
            # tenant_id='oneness', corpus_id='askmukthiguru' on all unstamped edges.
            # Before onboarding a second tenant, this script MUST be run first to
            # ensure pre-existing edges are stamped — otherwise new edges from tenant
            # B will coalesce to 'oneness' alongside the now-correctly-stamped ones
            # and the isolation gate will fail.
            #
            # Architecture decision (2026-09-13): unified model — one tenant_id='oneness'
            # for all teachers; Amma Bhagavan content distinguished by corpus_id /
            # teacher_id, not a separate tenant. Cross-teacher comparison queries are
            # DESIRABLE. Recorded in domain/spiritual_ontology.py (Gate 0.4).
            # Inject Custom Spiritual Guidance into LightRAG Prompts
            try:
                import lightrag.prompt

                spiritual_guidance = (
                    "\n\n"
                    "---Spiritual Domain Guidance---\n"
                    "When extracting entities from spiritual transcripts, pay close attention to:\n"
                    "- Teachers: Sadhguru, Sri Preethaji, Sri Krishnaji, Sri Amma Bhagavan, ISKCON.\n"
                    "- Concepts: Karma, Dharma, Consciousness, Beautiful State, Suffering, Oneness, Ego.\n"
                    "- Practices: Serene Mind, Soul Sync, Meditation, Yoga, Breathwork.\n"
                    "Extract relationships showing how teachers expound concepts, teach practices, and how practices lead to beautiful states (e.g. EXPOUNDS, TEACHES, PRACTICE_FOR, CONTRASTS_WITH).\n"
                    "Contextual Framing: Transcripts may include a '[Context: ...]' header at the beginning providing speaker, setting, and discourse background. "
                    "Use this contextual header to accurately identify the teacher/speaker and resolve pronouns (e.g., 'I', 'we', 'the master') to the named teacher. "
                    "Do NOT extract '[Context: ...]' itself as an entity or relationship.\n"
                )
                if "entity_extraction_system_prompt" in lightrag.prompt.PROMPTS:
                    lightrag.prompt.PROMPTS["entity_extraction_system_prompt"] += spiritual_guidance
                if "entity_extraction_json_system_prompt" in lightrag.prompt.PROMPTS:
                    lightrag.prompt.PROMPTS["entity_extraction_json_system_prompt"] += (
                        spiritual_guidance
                    )
                logger.info(
                    "Spiritual domain guidance and custom entity types injected into LightRAG prompts."
                )
            except Exception as pe:
                logger.warning(f"Failed to inject custom spiritual prompts to LightRAG: {pe}")

            # Async initialize storages (checks DB connections). Retried: over a public
            # TCP-proxy hop (e.g. this service driven against Railway from outside its
            # private network) the first connect can transiently time out.
            @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
            async def _init_storages():
                await self.rag.initialize_storages()

            await _init_storages()

            self._initialized = True
            logger.info("✅ LightRAG Service successfully initialized.")
        except Exception as e:
            logger.error(f"❌ Failed to initialize LightRAG: {e}", exc_info=True)

    def determine_retrieval_mode(self, query: str, default: str = "hybrid") -> str:
        """Route query between 'local', 'global', and 'hybrid' retrieval modes."""
        return determine_retrieval_mode(query, default=default)

    def canonicalize_entity(self, name: str) -> str:
        """Resolve an entity name variation to its canonical form."""
        return canonicalize_entity(name)

    def canonicalize_query(self, query: str) -> str:
        """Canonicalize teacher and concept aliases in query text before graph retrieval."""
        return canonicalize_query(query)

    async def aquery(
        self,
        query: str,
        mode: str = "hybrid",
        only_need_context: bool = False,
        canonicalize: bool = True,
    ) -> str:
        """
        Execute GraphRAG query async with 5-min result caching.
        Supported Modes:
          - 'local': low-level entity/quote definitions, specific practices
          - 'global': high-level multi-hop conceptual themes, macro-synthesis
          - 'hybrid': balanced multi-concept queries connecting entities to macro themes
          - 'auto': dynamically routes between 'local', 'global', and 'hybrid'

        When ``only_need_context=False`` (the default answer-generation path), the
        raw LightRAG result is a single string. For structured merging with Qdrant
        results, use ``aquery_structured()`` which returns both the text and
        extracted entity metadata.
        """
        # Dual-Level Dynamic Mode Routing:
        actual_mode = mode.lower() if isinstance(mode, str) else "hybrid"
        if actual_mode == "auto":
            actual_mode = determine_retrieval_mode(query, default="hybrid")
            logger.info(
                f"LightRAG dual-level routing: query {q_tag(query)} routed to mode='{actual_mode}'"
            )

        # Query Entity Canonicalization:
        actual_query = canonicalize_query(query) if canonicalize else query

        # ponytail: 5min TTL cache for identical queries
        cache_disabled = getattr(settings, "latency_benchmark_cache_disabled", False)
        cache_key = _query_cache_key(actual_query, actual_mode, only_need_context)
        if not cache_disabled:
            with self._cache_lock:
                cached = self._query_cache.get(cache_key)
            if cached is not None:
                logger.info("LightRAG cache hit for query")
                return cached

        if not self._circuit.can_execute():
            logger.warning("Circuit breaker OPEN for lightrag — skipping graph query.")
            return ""

        if not self._initialized:
            await self.initialize()

        if not self.rag:
            logger.warning("LightRAG is not active, skipping graph query.")
            return "Knowledge graph is currently offline."

        from lightrag import QueryParam

        try:
            logger.info(
                f"Querying LightRAG graph (mode={actual_mode}, only_need_context={only_need_context})..."
            )
            query_timeout = float(getattr(settings, "lightrag_query_timeout_seconds", 30.0))
            result = await asyncio.wait_for(
                self.rag.aquery(
                    actual_query,
                    param=QueryParam(mode=actual_mode, only_need_context=only_need_context),
                ),
                timeout=query_timeout,
            )
            if not cache_disabled:
                with self._cache_lock:
                    self._query_cache[cache_key] = result
            self._circuit.record_success()
            return result
        except TimeoutError:
            logger.warning(f"LightRAG query timed out after {query_timeout}s — falling back")
            self._circuit.record_failure()
            return ""
        except Exception as e:
            # Check for common initialization error and retry once
            if "JsonDocStatusStorage not initialized" in str(e):
                logger.warning("LightRAG storage not initialized, retrying...")
                try:
                    await self.rag.initialize_storages()
                    result = await self.rag.aquery(
                        actual_query,
                        param=QueryParam(mode=actual_mode, only_need_context=only_need_context),
                    )
                    if not cache_disabled:
                        with self._cache_lock:
                            self._query_cache[cache_key] = result
                            self._index_cache_value(cache_key, result)
                    self._circuit.record_success()
                    return result
                except Exception as retry_err:
                    logger.error(f"LightRAG retry query failed: {retry_err}")
                    self._circuit.record_failure()
                    return ""
            logger.error(f"LightRAG query failed: {e}")
            self._circuit.record_failure()
            return ""

    async def aquery_structured(
        self, query: str, mode: str = "hybrid", canonicalize: bool = True
    ) -> dict[str, Any]:
        """GraphRAG query returning text + extracted entity metadata.

        Returns dict with keys:
          - ``text``: the LightRAG answer string
          - ``entities``: list of entity names found in the result
          - ``entity_types``: deduplicated entity types mentioned
        """
        text = await self.aquery(
            query, mode=mode, only_need_context=False, canonicalize=canonicalize
        )
        if not text:
            return {"text": "", "entities": [], "entity_types": []}

        import re

        entity_pattern = re.compile(r"\[([A-Z][a-zA-Z\s]{1,50})\]", re.MULTILINE)
        entities = list(dict.fromkeys(entity_pattern.findall(text)))[:20]

        return {
            "text": text,
            "entities": entities,
            "entity_types": [],
        }

    async def ainsert(
        self, text: str, file_paths: str | Optional[list[str]] = None, timeout: float = 180.0
    ) -> bool:
        """Insert new content into the graph asynchronously.

        Args:
            text: Text to extract entities from and insert into graph.
            file_paths: Optional source file paths for provenance tracking.
            timeout: Maximum seconds to wait for LightRAG internal extraction + merging.
                     Default 180s prevents runaway Sarvam API retry storms from blocking indefinitely.

        Returns:
            True if extraction completed within the timeout, False if it was
            skipped (LightRAG inactive, or a timeout). A timed-out insert is
            NOT retried automatically by this method — callers that want to
            know (e.g. for logging; LightRAG is enrichment, not the
            ingestion-blocking critical path — Qdrant is primary) should
            check this return value instead of assuming success
            (production-audit finding lightrag-1: this always returned None
            before, so a timeout was indistinguishable from success).
        """
        if not self._initialized:
            await self.initialize()

        if not self.rag:
            logger.warning("LightRAG is not active, skipping graph extraction.")
            return False

        logger.info(f"Extracting graph entities for inserted text ({len(text)} chars)...")
        try:
            await asyncio.wait_for(self.rag.ainsert(text, file_paths=file_paths), timeout=timeout)
            # Cached query results may now be missing this newly-written content.
            # P1-BE-2: scoped invalidation instead of a full cache flush — the
            # cache is keyed by query text only, so evict entries whose text
            # mentions a source file affected by this insertion (provenance
            # overlap); a bulk ingestion tick then no longer drops every
            # unrelated cached query (cold queries on each tick).
            self._invalidate_cache_for(text, file_paths=file_paths)
            return True
        except TimeoutError:
            logger.warning(
                f"LightRAG ainsert timed out after {timeout:.0f}s for text ({len(text)} chars). "
                f"Skipping this chunk — Qdrant vectors are already indexed."
            )
            return False
        except Exception as e:
            # Check for common initialization error and retry once
            if "JsonDocStatusStorage not initialized" in str(e):
                logger.warning("LightRAG storage not initialized during insertion, retrying...")
                await self.rag.initialize_storages()
                try:
                    await asyncio.wait_for(
                        self.rag.ainsert(text, file_paths=file_paths), timeout=timeout
                    )
                    self._invalidate_cache_for(text, file_paths=file_paths)
                    return True
                except TimeoutError:
                    logger.warning(
                        f"LightRAG ainsert timed out after retry ({timeout:.0f}s). Skipping."
                    )
                    return False
            else:
                raise

    async def safe_ainsert(
        self, text: str, file_paths: str | Optional[list[str]] = None, timeout: float = 180.0
    ) -> bool:
        """Insert into graph with full error suppression. Returns True on success, False on failure.

        Used by ingestion scripts where LightRAG is enrichment (not critical path).
        Qdrant vector ingestion is the primary store — graph extraction is bonus.
        """
        try:
            return await self.ainsert(text, file_paths=file_paths, timeout=timeout)
        except Exception as e:
            logger.error(f"LightRAG safe_ainsert failed (non-fatal): {e}")
            return False

    def _invalidate_cache_for(self, text: str, file_paths=None) -> None:
        """Scoped query-cache invalidation after an insertion.

        The query cache is keyed by (query, mode, only_need_context) only, so
        exact per-entity targeting is impossible; instead we evict entries
        whose cached result mentions any source file affected by this
        insertion. `_query_cache` (an `_IndexingTTLCache`) maintains a
        token -> cache_keys reverse index on every write, so this is an
        O(source tokens) lookup instead of the full linear scan + substring
        search of every cache entry this used to do on every ainsert (was
        O(chunks * cache_size * avg_result_length) during bulk ingestion).
        """
        try:
            source_tokens = set()
            if file_paths:
                for fp in file_paths if isinstance(file_paths, list) else [file_paths]:
                    if isinstance(fp, str):
                        for candidate in _cache_token_candidates(fp.strip().lower()):
                            source_tokens.add(candidate)
                        source_tokens.add(str(fp).split("/")[-1].lower())
            if not source_tokens:
                return
            with self._cache_lock:
                for token in source_tokens:
                    keys = self._query_cache.token_index.pop(token, None)
                    if not keys:
                        continue
                    for key in keys:
                        self._query_cache.pop(key, None)
        except Exception as e:  # invalidation is best-effort, never fatal
            logger.warning(f"LightRAG scoped cache invalidation failed (non-fatal): {e}")

    async def ainsert_chunked(
        self,
        text: str,
        file_paths: str | Optional[list[str]] = None,
        max_chunk_size: int = 8000,
        overlap: int = 500,
        sleep_between: float = 3.0,
    ):
        """Insert large texts into the graph in chunks to prevent SIGSEGV or OOM errors."""
        if not self._initialized:
            await self.initialize()

        if not self.rag:
            logger.warning("LightRAG is not active, skipping graph extraction.")
            return

        # Extract leading [Context: ...] header to preserve grounding across all sub-chunks
        context_match = re.match(r"^(\[Context:[^\]]+\]\s*)", text, re.DOTALL)
        context_header = ""
        body_text = text
        if context_match:
            context_header = context_match.group(1).strip()
            body_text = text[len(context_match.group(0)) :].strip()

        effective_max = (
            max(500, max_chunk_size - len(context_header) - 1) if context_header else max_chunk_size
        )

        def chunk_text(t: str, size: int, ov: int) -> list[str]:
            """FIXED: 1-char sliding window bug. See bulk_ingest_whisper.py."""
            chunks = []
            start = 0
            while start < len(t):
                end = min(start + size, len(t))
                if end < len(t):
                    for boundary_char in [". ", ".\n", "!\n", "?\n", "! ", "? "]:
                        last_boundary = t.rfind(boundary_char, start + size // 2, end)
                        if last_boundary != -1:
                            end = last_boundary + len(boundary_char)
                            break
                chunk = t[start:end].strip()
                if chunk:
                    formatted_chunk = (
                        f"{context_header}\n{chunk}".strip() if context_header else chunk
                    )
                    chunks.append(formatted_chunk)
                if end >= len(t):
                    break
                # Advance window — MUST make meaningful progress
                next_start = end - ov
                if next_start <= start:
                    next_start = end  # Skip overlap to prevent 1-char slide
                start = next_start
            return chunks

        chunks = chunk_text(body_text, effective_max, overlap)
        total = len(chunks)
        logger.info(
            f"LightRAG: Splitting {len(text):,} chars into {total} chunks "
            f"(context_header_preserved={bool(context_header)})"
        )

        for i, chunk in enumerate(chunks, 1):
            logger.info(f"LightRAG: Inserting chunk {i}/{total} ({len(chunk):,} chars)")
            try:
                await self.ainsert(chunk, file_paths=file_paths)
            except Exception as e:
                logger.error(f"LightRAG: Chunk {i}/{total} failed: {e}")
            if i < total:
                await asyncio.sleep(sleep_between)


# Singleton export
lightrag_service = LightRAGService()
