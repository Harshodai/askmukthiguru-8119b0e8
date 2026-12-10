"""Qdrant indexing operations: upsert, delete, backup, count, scroll."""

from __future__ import annotations

import functools
import logging
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from qdrant_client import QdrantClient
from qdrant_client.http.models import (
    FieldCondition,
    Filter,
    FilterSelector,
    MatchValue,
    PointStruct,
    VectorParams,
)

from app.config import settings
from services.qdrant.metrics import track_upsert_latency
from services.qdrant.multitenancy_guard import enforce_multitenancy
from services.qdrant.utils import QdrantUtils
from services.tenant_context import TenantContext, get_tenant_collection

logger = logging.getLogger(__name__)


class RightsRegisterUnavailable(RuntimeError):
    """The rights manifest exists but could not be read or parsed.

    Stamping ``unverified`` here would write points that
    ``require_licensed_domain_reads`` can never serve, with no ledger entry and
    no re-stamp path. A *missing* manifest is a legitimate state (D2: default
    ``unverified``); an *unreadable* one is an error and must stop the upsert.
    """


# (tuple of (manifest path, mtime_ns), ...) -> cleared map. Keyed on mtime so an edited register
# is picked up without a restart.
_RIGHTS_REGISTER_CACHE: Optional[tuple[tuple[tuple[str, int], ...], dict[str, bool]]] = None
_APPROVED_SUPPLEMENTAL_MANIFEST = "supplemental_youtube_rights_manifest_2026-12-09.json"
_SUPPLEMENTAL_SCHEMA = "first-person-supplemental-rights-manifest-v1"
_SUPPLEMENTAL_SOURCE_REGISTER = "docs/reviews/2026-12-09-new-youtube-rights-signoff.csv"


def _supplemental_rights_manifests(base_manifest: Path) -> list[Path]:
    """Return only the explicitly approved supplemental manifest, if present."""
    parent = base_manifest.parent
    if not parent.is_dir():
        return []
    path = parent / _APPROVED_SUPPLEMENTAL_MANIFEST
    return [path] if path.is_file() else []


def _load_supplemental_manifest(path: Path, base_manifest: Path) -> dict:
    """Load the named supplemental artifact after validating its provenance envelope."""
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != _SUPPLEMENTAL_SCHEMA:
        raise RightsRegisterUnavailable(f"unsupported supplemental rights schema: {path}")
    if data.get("base_manifest") != f"audits/evidence/{base_manifest.name}":
        raise RightsRegisterUnavailable(f"supplemental base manifest mismatch: {path}")
    if data.get("source_signoff_csv") != _SUPPLEMENTAL_SOURCE_REGISTER:
        raise RightsRegisterUnavailable(f"supplemental source register mismatch: {path}")
    assets = data.get("assets")
    if not isinstance(assets, list) or data.get("asset_count") != len(assets):
        raise RightsRegisterUnavailable(f"supplemental asset count mismatch: {path}")
    return data


def _load_rights_register() -> dict[str, bool]:
    """Load cleared assets from rights register / manifest. Returns map of canonical IDs/URLs to is_cleared."""
    global _RIGHTS_REGISTER_CACHE
    import json

    # One pinned path (first_person_serving_contract.RIGHTS_MANIFEST_RELPATH) shared with
    # the v10 builder, so a re-dated register cannot split the two. Relative first: inside
    # the image the working directory is /app, where audits/ is mounted.
    from services.first_person_serving_contract import RIGHTS_MANIFEST_RELPATH, rights_manifest_path

    possible_paths = [Path(RIGHTS_MANIFEST_RELPATH), rights_manifest_path()]
    manifest_path = next((p for p in possible_paths if p.is_file()), None)
    if manifest_path is None:
        # No register at all: nothing is cleared (D2 default). Not cached, so a
        # manifest dropped in later is seen on the next call.
        return {}

    manifest_paths = [manifest_path, *_supplemental_rights_manifests(manifest_path)]

    try:
        stamp = tuple((str(p), p.stat().st_mtime_ns) for p in manifest_paths)
        if _RIGHTS_REGISTER_CACHE is not None and _RIGHTS_REGISTER_CACHE[0] == stamp:
            return _RIGHTS_REGISTER_CACHE[1]
        cleared_map: dict[str, bool] = {}
        for idx, path in enumerate(manifest_paths):
            data = (
                _load_supplemental_manifest(path, manifest_path)
                if idx > 0
                else json.loads(path.read_text(encoding="utf-8"))
            )
            for asset in data.get("assets", []):
                status = str(asset.get("rights_status") or "")
                review_status = str(asset.get("owner_review_status") or "")
                is_cleared = status in (
                    "confirmed_channel_owner",
                    "confirmed_video_owner",
                    "cleared",
                ) or review_status.startswith("owner_confirmed")
                for key_field in ("canonical_source_url", "video_id", "source_asset_id"):
                    val = asset.get(key_field)
                    if val and isinstance(val, str) and val.strip():
                        key = val.strip()
                        if idx > 0 and not is_cleared and cleared_map.get(key) is True:
                            continue
                        cleared_map[key] = is_cleared
                        if key_field == "canonical_source_url":
                            lowered = _host_lowered(key)
                            if idx > 0 and not is_cleared and cleared_map.get(lowered) is True:
                                continue
                            cleared_map[lowered] = is_cleared
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise RightsRegisterUnavailable(
            f"rights manifest {manifest_path} unreadable: {exc}"
        ) from exc

    _RIGHTS_REGISTER_CACHE = (stamp, cleared_map)
    return cleared_map


def _host_lowered(url: str) -> str:
    """Lowercase scheme and host only. YouTube ids and URL paths are case-sensitive:
    folding them let one video inherit another's "licensed" status."""
    try:
        parts = urlparse(url)
    except ValueError:
        return url
    if not parts.netloc:
        return url
    return parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower()).geturl()


_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
)


def is_youtube_source_url(source_url: str | None) -> bool:
    """Strict URL host parser (fixes CodeQL #1976 incomplete URL substring check)."""
    if not source_url:
        return False
    try:
        parsed = urlparse(source_url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        return host in _YOUTUBE_HOSTS
    except ValueError:
        return False


def resolve_source_rights_status(source_url: str, video_id: Optional[str] = None) -> str:
    """DE-4.4: Look up source in rights register. Returns 'licensed' if registered and cleared, else 'unverified'."""
    cleared_map = _load_rights_register()
    candidates = []
    if source_url and source_url.strip():
        candidates.append(source_url.strip())
        candidates.append(_host_lowered(source_url.strip()))
    if video_id and video_id.strip():
        candidates.append(video_id.strip())
    if source_url and is_youtube_source_url(source_url):
        try:
            from ingest.youtube_loader import extract_video_id

            extracted_vid = extract_video_id(source_url)
            if extracted_vid:
                candidates.append(extracted_vid)
        except Exception:
            pass

    for cand in candidates:
        if cand in cleared_map:
            return "licensed" if cleared_map[cand] else "unverified"

    return "unverified"


def resolve_payload_rights_status(payload: dict) -> str:
    """Rights status for a point payload about to be written.

    A2/A3 (2026-12-10): ingest/pipeline.py stamps source_release_lookup="degraded_fallback"
    when the release-registry lookup failed. X40: no registry answer is not a rights
    answer, so that source stays "unverified" even if the curated register clears it.
    """
    if payload.get("source_release_lookup") == "degraded_fallback":
        return "unverified"
    return resolve_source_rights_status(
        source_url=payload.get("source_url") or "",
        video_id=payload.get("video_id"),
    )


def get_chunker_version(payload: Optional[dict]) -> str:
    """Read chunker_version from payload. Legacy points return 'unknown_legacy' — never guess."""
    if not payload:
        return "unknown_legacy"
    val = payload.get("chunker_version")
    return str(val) if val else "unknown_legacy"


def get_parent_id_scheme(payload: Optional[dict]) -> str:
    """Read parent_id_scheme from payload. Legacy points without parent_id_scheme return 'legacy'."""
    if not payload:
        return "legacy"
    val = payload.get("parent_id_scheme")
    return str(val) if val else "legacy"


def retry_with_backoff(max_retries=3, initial_delay=1):
    """Exponential backoff decorator for Qdrant operations with jitter."""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            import random

            delay = initial_delay
            last_exception = None
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    last_exception = e
                    if attempt == max_retries - 1:
                        break
                    jittered = delay + random.uniform(0, delay)
                    logger.warning(
                        f"Qdrant {func.__name__} failed (attempt {attempt + 1}/{max_retries}): {e}. Retrying in {jittered:.2f}s..."
                    )
                    time.sleep(jittered)
                    delay *= 2

            logger.error(f"Qdrant {func.__name__} failed after {max_retries} attempts.")
            if last_exception is not None:
                raise last_exception
            raise RuntimeError(f"Qdrant {func.__name__} failed after {max_retries} attempts.")

        return wrapper

    return decorator


class QdrantIndexer:
    """Handles chunk upsert, source-level deletion, backup, and counts."""

    def __init__(
        self,
        client: QdrantClient,
        collection: Optional[str] = None,
        dense_vector_name: Optional[str] = None,
        sparse_vector_name: Optional[str] = None,
    ) -> None:

        self._client = client
        if collection:
            self._collection = collection
        else:
            # Use tenant context for collection name to support multi-tenancy
            self._collection = get_tenant_collection(settings.qdrant_collection)
        self._utils = QdrantUtils()
        self._dense_vector_name = dense_vector_name
        self._sparse_vector_name = sparse_vector_name

    def _get_vector_names(self) -> tuple[Optional[str], Optional[str]]:
        """Resolve (dense_name, sparse_name) for points in this collection.

        If dense_name is None, collection uses an unnamed vector (single vector).
        If dense_name is a string (e.g. 'dense', 'passage_dense'), named vectors are used.
        """
        dense_name = getattr(self, "_dense_vector_name", None)
        sparse_name = getattr(self, "_sparse_vector_name", None)
        if dense_name is not None:
            return dense_name, sparse_name

        dense_name = "dense"
        sparse_name = "sparse"
        collection_name = getattr(self, "_collection", None) or ""
        try:
            info = self._client.get_collection(collection_name)
            params = getattr(getattr(info, "config", None), "params", None)
            if params:
                vectors = getattr(params, "vectors", None)
                if isinstance(vectors, dict):
                    if "passage_dense" in vectors:
                        dense_name = "passage_dense"
                    elif "dense" in vectors:
                        dense_name = "dense"
                    elif vectors:
                        dense_name = next(iter(vectors.keys()))
                elif isinstance(vectors, VectorParams):
                    dense_name = None

                sparse_vectors = getattr(params, "sparse_vectors", None)
                if isinstance(sparse_vectors, dict):
                    if "passage_sparse" in sparse_vectors:
                        sparse_name = "passage_sparse"
                    elif "sparse" in sparse_vectors:
                        sparse_name = "sparse"
                    elif sparse_vectors:
                        sparse_name = next(iter(sparse_vectors.keys()))
                elif sparse_vectors is None:
                    sparse_name = None
        except Exception:
            if collection_name and (
                "first_person" in collection_name or "fp_context" in collection_name
            ):
                dense_name = "passage_dense"
                sparse_name = "passage_sparse"

        self._dense_vector_name = dense_name
        self._sparse_vector_name = sparse_name
        return dense_name, sparse_name

    @enforce_multitenancy
    @retry_with_backoff(max_retries=3)
    @track_upsert_latency
    def upsert_chunks(
        self,
        texts: list[str],
        vectors: list[list[float]],
        metadatas: list[dict],
        sparse_vectors: Optional[list[dict]] = None,
        replace_source_url: Optional[str] = None,
    ) -> int:
        """
        Batch upsert text chunks with dense + optional sparse vectors.

        Uses deterministic IDs based on source_url:chunk_index:raptor_level
        for automatic deduplication on re-ingestion.
        """
        # Safe source replacement is two-phase: snapshot existing point IDs,
        # fully upsert the new batch, then delete only stale IDs. This prevents a
        # failed embed/upsert from erasing a previously healthy source.
        old_source_ids: set = set()
        if replace_source_url:
            old_source_ids = self._source_point_ids(replace_source_url)

        len_texts, len_vectors, len_metadatas = len(texts), len(vectors), len(metadatas)
        if not (len_texts == len_vectors == len_metadatas):
            raise ValueError(
                f"upsert_chunks: length mismatch — texts={len_texts}, "
                f"vectors={len_vectors}, metadatas={len_metadatas}"
            )

        # ------------------------------------------------------------------
        # Quality gate at the storage boundary — the LAST line of defence.
        #
        # `ingest/pipeline.py:_embed_and_upsert` gates earlier (before embedding,
        # so it also saves the embed cost), but it is not the only writer:
        # `ingest/raptor.py:118` upserts LLM-generated summaries, and several
        # standalone scripts under scripts/ingestion/ build chunks themselves and
        # never touch IngestionPipeline at all. The 2026-08-01 audit found 29.4%
        # of the live corpus contaminated precisely because validation lived on
        # one path instead of at the chokepoint every path must cross.
        #
        # Gating here means no caller — pipeline, RAPTOR, ad-hoc script, or a
        # script written next year — can put LLM chain-of-thought or an ASR
        # decoder loop into the corpus. Rejections are logged with the matched
        # artifact so they stay auditable, never silently dropped.
        # ------------------------------------------------------------------
        from services.text_quality_filter import select_clean

        keep, rejected = select_clean(texts)
        if rejected:
            logger.warning(
                "upsert_chunks: rejected %d/%d chunks failing the quality gate "
                "(collection=%s). First: %r in %r",
                len(rejected),
                len_texts,
                self._collection,
                rejected[0][1],
                rejected[0][2],
            )
            self._record_gate_rejections(rejected, metadatas)
            texts = [texts[i] for i in keep]
            vectors = [vectors[i] for i in keep]
            metadatas = [metadatas[i] for i in keep]
            if sparse_vectors:
                sparse_vectors = [
                    sparse_vectors[i] if i < len(sparse_vectors) else {} for i in keep
                ]
        if not texts:
            logger.warning(
                "upsert_chunks: every chunk was rejected by the quality gate "
                "(collection=%s) — nothing written",
                self._collection,
            )
            return 0

        # ------------------------------------------------------------------
        # Batch-level repeat guard. The quality gate above judges one chunk at
        # a time and therefore cannot see a generator stuck in a loop: each of
        # the 227 identical copies found in the 2026-08-01 corpus measurement
        # was individually innocent, and `make_point_id` hashes chunk_index, so
        # every copy earned its own point id and all of them persisted.
        # The signal only exists across the batch — exactly what this layer can
        # see and the per-chunk filter cannot.
        # ------------------------------------------------------------------
        from services.text_quality_filter import collapse_repeats, is_repeat_alarm

        sources = [m.get("source_url") or "__missing_source__" for m in metadatas]
        point_ids = []
        for i, m in enumerate(metadatas):
            pid = m.get("point_id") or self._utils.make_point_id(
                m.get("source_url", ""),
                m.get("chunk_index", i),
                m.get("raptor_level", 0),
            )
            point_ids.append(pid)
        keep_unique, repeats = collapse_repeats(texts, sources, metadatas=metadatas)
        if repeats:
            worst_text, worst_count, worst_source = repeats[0]
            dropped_total = sum(count for _, count, _ in repeats)
            alarm = is_repeat_alarm(repeats)
            # A handful of duplicates is ordinary; a run of them means the
            # upstream writer stopped advancing, and the corpus damage starts
            # before this gate. Say so loudly enough to be actionable.
            (logger.error if alarm else logger.warning)(
                "upsert_chunks: collapsed %d duplicate chunks across %d distinct "
                "texts (collection=%s). Worst: %d copies of %r from source %r.%s",
                dropped_total,
                len(repeats),
                self._collection,
                worst_count,
                worst_text,
                worst_source,
                " A repeat run this long indicates an upstream generator loop — "
                "investigate the writer, not just this batch."
                if alarm
                else "",
            )

            # Reconcile stale Qdrant points for dropped duplicate chunks before upsert
            keep_set = set(keep_unique)
            stale_point_ids = [point_ids[i] for i in range(len(metadatas)) if i not in keep_set]

            if stale_point_ids:
                try:
                    self._client.delete(
                        collection_name=self._collection,
                        points_selector=stale_point_ids,
                    )
                except Exception as exc:
                    logger.warning("Failed to delete stale Qdrant points before upsert: %s", exc)

            texts = [texts[i] for i in keep_unique]
            vectors = [vectors[i] for i in keep_unique]
            metadatas = [metadatas[i] for i in keep_unique]
            point_ids = [point_ids[i] for i in keep_unique]
            if sparse_vectors:
                sparse_vectors = [
                    sparse_vectors[i] if i < len(sparse_vectors) else {} for i in keep_unique
                ]

        dense_name, sparse_name = self._get_vector_names()
        points = []
        for i, (text, vector, meta, point_id) in enumerate(
            zip(texts, vectors, metadatas, point_ids)
        ):
            # Build vector payload (named vs unnamed single vector)
            if dense_name is None:
                vector_dict = vector
            else:
                vector_dict = {dense_name: vector}
                if sparse_vectors and i < len(sparse_vectors) and sparse_name:
                    sparse_vec = sparse_vectors[i]
                    # Only include sparse if it has meaningful data to avoid 400 Bad Request
                    if sparse_vec and (
                        len(sparse_vec.get("indices", [])) > 0 or len(sparse_vec) > 0
                    ):
                        vector_dict[sparse_name] = self._utils.sparse_dict_to_vector(sparse_vec)

            # `phonetic_tokens` is no longer written. It existed to feed a
            # phonetic prefetch in QdrantSearcher that was removed for latency
            # (see the "Dropping the extra summary/phonetic prefetches" comment
            # there), leaving a per-chunk token list on every point that nothing
            # queried — 36% of blue and 100% of green. Restoring Indic
            # misspelling tolerance means re-adding BOTH the prefetch and this
            # write; services/phonetic.py:IndicPhoneticMatcher is still there for that.
            payload = {"text": text, **meta}
            # Graph-link metadata is optional for backward-compatible corpus
            # writes, but when present it is normalized to compact lists so
            # Qdrant payload filters and GraphRAG provenance share one contract.
            for _field in ("entity_ids", "graph_node_ids", "context_cluster_ids"):
                if _field in payload and payload[_field] is None:
                    payload[_field] = []
                elif _field in payload and not isinstance(payload[_field], list):
                    payload[_field] = [payload[_field]]
            payload.setdefault("tenant_id", TenantContext.get() or settings.default_tenant_id)
            payload.setdefault("corpus_id", settings.default_corpus_id)
            # Task #17 rights gate (services/qdrant/searcher.py) mandatorily filters on
            # this field when settings.require_licensed_domain_reads is True.
            # DE-4.4: Look up source in rights register. Registered and cleared -> "licensed", else -> "unverified".
            rights_stat = resolve_payload_rights_status(payload)
            payload["domain_rights_status"] = rights_stat
            payload["rights_status"] = rights_stat

            # DE-0.2: Stamp source_release_version (int) and content_checksum (str)
            rel_ver = payload.get("source_release_version")
            if rel_ver is None:
                rel_ver = payload.get("source_version") or getattr(
                    settings, "corpus_release_fallback_version", 1
                )
            try:
                payload["source_release_version"] = int(rel_ver)
            except (TypeError, ValueError):
                payload["source_release_version"] = 1

            chk = payload.get("content_checksum")
            if not chk or not isinstance(chk, str):
                import hashlib

                chk = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
            payload["content_checksum"] = str(chk)

            # Teacher attribution gate (Gate 0.1). Prevents points from ever persisting
            # without teacher_id / teacher_ids, ensuring no scoped retrieval fails silently.
            if not payload.get("teacher_id") or not payload.get("teacher_ids"):
                from services.teacher_attribution import resolve_teacher_attribution

                _, resolved_tid, resolved_tids = resolve_teacher_attribution(
                    title=payload.get("title") or "",
                    source_url=payload.get("source_url") or "",
                    speaker=payload.get("speaker") or "",
                    chunks=[text],
                    tags=payload.get("tags") or [],
                )
                from services.teacher_attribution import UNATTRIBUTED_TEACHER_ID

                # Unmatched sources get the explicit "unattributed" sentinel (never a real
                # teacher, never empty) so scoped retrieval and serving gates exclude them;
                # identity is never inferred (ADR multi-guru G15). Assign rather than
                # setdefault: an existing empty value must not survive.
                if not payload.get("teacher_id"):
                    payload["teacher_id"] = resolved_tid or UNATTRIBUTED_TEACHER_ID
                if not payload.get("teacher_ids"):
                    payload["teacher_ids"] = resolved_tids
            # DE-1.2: Deterministic parent_id and parent_id_scheme for new writes
            source_url = payload.get("source_url") or ""
            parent_index = payload.get("parent_index", payload.get("chunk_index", i))
            if not payload.get("parent_id"):
                import uuid

                # RAPTOR summaries reuse chunk_index as their cluster number, so
                # without their level in the key summary k of a video shared a
                # parent_id with verbatim leaf parent k and group_by=parent_id
                # merged machine summary and teacher words into one group.
                level = payload.get("raptor_level") or 0
                parent_key = (
                    f"{source_url}:raptor{level}:{parent_index}"
                    if level
                    else f"{source_url}:{parent_index}"
                )
                payload["parent_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, parent_key))
                payload["parent_id_scheme"] = "deterministic_v1"
            else:
                payload.setdefault("parent_id_scheme", "deterministic_v1")

            # Build provenance. Without these, a chunk embedded by one model is
            # indistinguishable from a chunk embedded by another, and there is no
            # way to ask which chunks are stale relative to the current encoder.
            # The startup dimension check only catches a whole-collection size
            # mismatch — it cannot see two same-dimension models, or a chunker
            # change applied to part of the corpus. Absent on pre-existing points,
            # so readers must treat a missing value as "unknown_legacy", never as
            # "matches current".
            # DE-2.2: Per-candidate gate_verdict and gate_reason on accepted points
            payload.setdefault("gate_verdict", "accepted")
            payload.setdefault("gate_reason", "clean")
            payload.setdefault("embedding_model", settings.embedding_model)
            payload.setdefault("embedding_dimension", settings.embedding_dimension)
            payload.setdefault(
                "chunker_version",
                "boundary_v1:1200/1"
                if getattr(settings, "use_boundary_chunker", True)
                else "recursive_v1:1200/200",
            )
            point = PointStruct(
                id=point_id,
                vector=vector_dict,
                payload=payload,
            )
            points.append(point)

        # Batch upsert in chunks of 200 (bumped from 100 — Task E2.6; safe for the
        # payload sizes used here: text + small meta per point).
        batch_size = 200
        for i in range(0, len(points), batch_size):
            batch = points[i : i + batch_size]
            self._client.upsert(
                collection_name=self._collection,
                points=batch,
            )

        if replace_source_url and old_source_ids:
            new_source_ids = {point.id for point in points}
            stale_ids = list(old_source_ids - new_source_ids)
            if stale_ids:
                self._client.delete(
                    collection_name=self._collection,
                    points_selector=stale_ids,
                )
                logger.info(
                    "Source replacement completed: source=%s old_points=%d new_points=%d stale_deleted=%d",
                    replace_source_url,
                    len(old_source_ids),
                    len(new_source_ids),
                    len(stale_ids),
                )

        logger.info(f"Upserted {len(points)} chunks to {self._collection}")
        return len(points)

    def _record_gate_rejections(
        self,
        rejected: list[tuple[int, str, str]],
        metadatas: list[dict],
    ) -> None:
        """DE-0.5: Persist quality gate rejections at chokepoint to ledger and Prometheus metrics."""
        from app.metrics import (
            CORPUS_GATE_REJECTIONS_PERSIST_FAILED_TOTAL,
            CORPUS_GATE_REJECTIONS_PERSISTED_TOTAL,
            INGEST_QUALITY_GATE_REJECTIONS_TOTAL,
        )

        rows_to_insert = []
        for idx, artifact, _preview in rejected:
            reason = str(artifact).strip() if artifact else "unknown"
            if "graceful" in reason.lower():
                reason = "graceful_degradation"
            elif "loop" in reason.lower() or "repetition" in reason.lower():
                reason = "repetition_loop"
            elif reason not in (
                "too_short",
                "high_html_ratio",
                "low_spiritual_score",
                "prompt_injection",
            ):
                reason = "artifact_detected"

            try:
                INGEST_QUALITY_GATE_REJECTIONS_TOTAL.labels(
                    reason=reason,
                    tier="chokepoint",
                    layer="chokepoint",
                ).inc()
            except Exception as m_err:
                logger.debug("Failed to record quality gate rejection metric: %s", m_err)

            meta = metadatas[idx] if idx < len(metadatas) else {}
            source_url = str(meta.get("source_url") or "unknown")
            chunk_idx = meta.get("chunk_index", idx)
            point_id = self._utils.make_point_id(
                source_url,
                chunk_idx,
                meta.get("raptor_level", 0),
            )
            # DE-2.2: ensure logged and persisted rejection carries gate_verdict: "rejected" with its reason
            logger.warning(
                "upsert_chunks: rejected chunk failing quality gate: point_id=%s source_url=%s gate_verdict=rejected reason=%s",
                point_id,
                source_url,
                reason,
            )
            rows_to_insert.append(
                {
                    "source_url": source_url,
                    "chunk_index": chunk_idx,
                    "gate_layer": "chokepoint",
                    "gate_verdict": "rejected",
                    "reason": reason,
                    "gate_reason": reason,
                    "matched_span": str(artifact)[:500],
                    "point_id": str(point_id),
                }
            )

        if rows_to_insert:
            try:
                from app.telemetry_db import _get_client

                client = _get_client()
                if client is not None:
                    client.table("corpus_gate_rejections").insert(rows_to_insert).execute()
                    for _ in rows_to_insert:
                        try:
                            CORPUS_GATE_REJECTIONS_PERSISTED_TOTAL.inc()
                        except Exception:
                            pass
                else:
                    raise RuntimeError("telemetry DB client unavailable")
            except Exception as db_err:
                # X40: a rejection that cannot be audited must not vanish. This used
                # to log + count and carry on (best-effort), so a ledger outage silently
                # lost audit rows; it now raises like pipeline.py / quality_gate.py.
                # The rejected chunks were already filtered out above, so raising stops
                # the job without ever accepting a rejected item.
                logger.error(
                    "Failed to persist %d corpus_gate_rejections row(s): %s",
                    len(rows_to_insert),
                    db_err,
                )
                try:
                    CORPUS_GATE_REJECTIONS_PERSIST_FAILED_TOTAL.inc(len(rows_to_insert))
                except Exception:
                    pass
                from ingest.quality_gate import RejectionLedgerPersistenceError

                raise RejectionLedgerPersistenceError(
                    "chokepoint rejected chunks but could not persist their rejection ledger rows"
                ) from db_err

    def check_source_exists(self, source_url: str) -> bool:
        """Check if any points with this source_url already exist (dedup check)."""
        try:
            results, _ = self._client.scroll(
                collection_name=self._collection,
                scroll_filter=Filter(
                    must=[FieldCondition(key="source_url", match=MatchValue(value=source_url))]
                ),
                limit=1,
                with_payload=False,
            )
            return len(results) > 0
        except Exception as e:
            logger.warning("Qdrant has_source query failed: %s", e)
            return False

    def _scroll_all_by_source(
        self, collection_name: str, source_url: str, page_size: int = 1000
    ) -> list:
        """Scroll every point for a source, following the offset cursor to exhaustion.

        A single fixed-limit scroll silently truncates long sources; because
        restore_from_backup deletes before it restores, that truncation is
        unrecoverable data loss rather than a merely-degraded copy.
        """
        records: list = []
        offset = None
        while True:
            page, next_offset = self._client.scroll(
                collection_name=collection_name,
                scroll_filter=Filter(
                    must=[FieldCondition(key="source_url", match=MatchValue(value=source_url))]
                ),
                limit=page_size,
                with_payload=True,
                with_vectors=True,
                offset=offset,
            )
            records.extend(page)
            if next_offset is None or not page:
                break
            offset = next_offset
        return records

    def _source_point_ids(self, source_url: str, page_size: int = 1000) -> set:
        """Return every point ID belonging to a source without fetching vectors."""
        ids: set = set()
        offset = None
        while True:
            page, next_offset = self._client.scroll(
                collection_name=self._collection,
                scroll_filter=Filter(
                    must=[FieldCondition(key="source_url", match=MatchValue(value=source_url))]
                ),
                limit=page_size,
                with_payload=False,
                with_vectors=False,
                offset=offset,
            )
            ids.update(p.id for p in page)
            if next_offset is None or not page:
                break
            offset = next_offset
        return ids

    def backup_source(self, source_url: str, backup_collection: str) -> bool:
        """
        Copy all points for a source to a backup collection.
        Acts as a safety net before re-processing.
        """
        try:
            # Ensure backup collection exists
            collections = [c.name for c in self._client.get_collections().collections]
            if backup_collection not in collections:
                source_config = self._client.get_collection(self._collection).config.params
                self._client.create_collection(
                    collection_name=backup_collection,
                    vectors_config=source_config.vectors,
                    sparse_vectors_config=source_config.sparse_vectors,
                )
                logger.info(f"Created backup collection: {backup_collection}")

            points = self._scroll_all_by_source(self._collection, source_url)

            if not points:
                return False

            # Convert to PointStruct for upsert
            backup_points = []
            for p in points:
                backup_points.append(PointStruct(id=p.id, vector=p.vector, payload=p.payload))

            self._client.upsert(collection_name=backup_collection, points=backup_points)
            logger.info(
                f"Backed up {len(backup_points)} points for {source_url} to {backup_collection}"
            )
            return True
        except Exception as e:
            logger.error(f"Backup failed for {source_url}: {e}")
            return False

    def restore_from_backup(self, source_url: str, backup_collection: str) -> bool:
        """
        Restore a single source from a backup collection into the main collection.

        Iceberg-style rollback counterpart to backup_source(): deletes whatever is
        currently indexed for source_url in the main collection, then re-upserts the
        backed-up points. Used when a downstream step (RAPTOR, LightRAG, Neo4j
        consolidation) fails after a source has already been re-ingested, so a
        partially-processed source never gets left indexed.

        ponytail: promoted from scripts/migrate_data.py's standalone free function —
        single source of truth for restore logic instead of two copies.
        """
        try:
            # Read the backup BEFORE destroying the live copy: deleting first meant an
            # empty or failed backup read left the source erased with nothing to restore.
            points = self._scroll_all_by_source(backup_collection, source_url)

            if not points:
                logger.warning(
                    f"No backup data found for {source_url} in {backup_collection}; "
                    "leaving the currently-indexed copy untouched"
                )
                return False

            self.delete_by_source(source_url)

            restore_points = [
                PointStruct(id=p.id, vector=p.vector, payload=p.payload) for p in points
            ]
            self._client.upsert(collection_name=self._collection, points=restore_points)
            logger.info(f"Restored {len(restore_points)} points from backup for {source_url}")
            return True
        except Exception as e:
            logger.error(f"Restore failed for {source_url}: {e}")
            return False

    def prune_backups(self, prefix: str, max_backups: int = 5) -> None:
        """
        List all collections with the given prefix and keep only the last N.
        Deletes the oldest collections based on alphanumeric order (works with timestamps).
        """
        try:
            collections = [c.name for c in self._client.get_collections().collections]
            backups = sorted([c for c in collections if c.startswith(prefix)])

            if len(backups) > max_backups:
                to_delete = backups[: len(backups) - max_backups]
                for coll in to_delete:
                    logger.info(f"Pruning old backup collection: {coll}")
                    self._client.delete_collection(coll)
        except Exception as e:
            logger.error(f"Failed to prune backups: {e}")

    def delete_by_source(self, source_url: str) -> None:
        """Delete all points with a given source_url (for re-ingestion)."""
        try:
            self._client.delete(
                collection_name=self._collection,
                points_selector=FilterSelector(
                    filter=Filter(
                        must=[FieldCondition(key="source_url", match=MatchValue(value=source_url))]
                    )
                ),
            )
            logger.info(f"Deleted existing points for source: {source_url}")
        except Exception as e:
            logger.error(f"Failed to delete points for {source_url}: {e}")

    def get_all_texts(self, page_size: int = 10000) -> list[dict]:
        """Retrieve all stored texts with metadata via paginated scroll."""
        all_records = []
        offset = None

        while True:
            records, next_offset = self._client.scroll(
                collection_name=self._collection,
                limit=page_size,
                with_payload=True,
                with_vectors=False,
                offset=offset,
            )
            all_records.extend(records)

            if next_offset is None or len(records) == 0:
                break
            offset = next_offset

        return [
            {
                "text": r.payload.get("text", ""),
                "source_url": r.payload.get("source_url", ""),
                "domain_rights_status": r.payload.get("domain_rights_status", "unverified"),
                "title": r.payload.get("title", ""),
                "speaker": r.payload.get("speaker", "Unknown"),
                "topic": r.payload.get("topic", "Spiritual"),
                "chunk_index": r.payload.get("chunk_index", 0),
                "content_type": r.payload.get("content_type", ""),
                "raptor_level": r.payload.get("raptor_level", 0),
                "chunker_version": get_chunker_version(r.payload),
                "parent_id_scheme": get_parent_id_scheme(r.payload),
            }
            for r in all_records
        ]

    def count(self) -> int:
        """Get total number of indexed chunks."""
        info = self._client.get_collection(self._collection)
        return info.points_count
