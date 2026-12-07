"""
Mukthi Guru — SOTA Bulk Asynchronous Video & URL Ingestion Pipeline (bulk_ingest_async)

Integrates 7-Layer Production Ingestion Stack:
  1. SSRF Safety Validation & URL Resolution
  2. Transcript Council & Native Zero-Edit LLM Polisher
  3. Contextual Boundary Chunking (Sentence-Aligned + Anthropic Context Headers)
  4. BAAI/bge-m3 Dense & Sparse Hybrid Vector Indexing (Qdrant)
  5. RAPTOR Hierarchical Tree Clustering & Summarization
  6. LightRAG Entity & Relationship Knowledge Graph Extraction (Neo4j)
  7. OKF (Ontological Knowledge Framework) 5-Node Transformation Arc Extraction

Usage:
    python3 -m scripts.ingestion.bulk_ingest_video --input /path/to/urls_or_videos.txt --workers 2
    python3 -m scripts.ingestion.bulk_ingest_video --url https://www.youtube.com/watch?v=Rusm0REkN8c
    python3 -m scripts.ingestion.bulk_ingest_video --input /path/to/urls.txt --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import neo4j as _neo4j_lib

# Bootstrap backend import path
BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_DIR))

# Env defaults MUST land before `app.config` is imported: Settings() resolves
# the embedding/reranker backend names (config default: flagembedding) and the
# Supabase URL at construction time, so setting them later — as this script
# used to do inside bulk_ingest_async() — arrived after `settings` was already
# built and had no effect (production-audit finding bulk-ingest-env-hoist).
if not os.environ.get("SUPABASE_URL"):
    os.environ["SUPABASE_URL"] = "http://localhost:54321"

# Quantized ML backends: ONNX INT8 for BGE-M3 (4x lower RAM, 2x faster CPU encode)
os.environ.setdefault("EMBEDDING_BACKEND", "onnx_int8")
os.environ.setdefault("RERANKER_BACKEND", "onnx_int8")

from app.config import settings
from ingest.handlers.checkpoint import IngestionCheckpoint
from ingest.pipeline import IngestionPipeline, _okf_extract_for_video, canonical_governed_video_id
from services.embedding_service import EmbeddingService
from services.openrouter_service import OpenRouterService
from services.qdrant_service import QdrantService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("bulk_ingest_async")

# Local-file path used only when neither Redis nor Supabase is configured —
# see IngestionCheckpoint's own tiered fallback.
STATE_FILE = Path(__file__).parent / "bulk_ingest_state.json"


def discover_inputs(input_path: Optional[str], single_url: Optional[str]) -> list[str]:
    """Resolves inputs from text files, video directories, or direct URLs.

    De-duplicates the resulting list (order-preserving) — production-audit
    finding IC-4: an input list with the same URL entered twice was dispatched
    as two concurrent workers for the same source with no de-dup, on top of
    the outer checkpoint here already being a disjoint, non-atomic keyspace
    from the pipeline's own idempotency gate (a separate, deeper issue this
    script alone can't close — see IngestionCheckpoint.acquire_lock in
    ingest/handlers/checkpoint.py for the pipeline-side mitigation).
    """
    if single_url:
        return [single_url.strip()]
    if not input_path:
        return []

    p = Path(input_path)
    if p.is_file():
        if p.suffix == ".json":
            # JSON input files are parsed as JSON values — never split into
            # lines (a URL list written as one JSON array is a single line).
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                data = [data]
            raw = [
                str(item).strip()
                for item in data
                if str(item).strip() and not str(item).strip().startswith("#")
            ]
        elif p.suffix in {".txt", ".csv"}:
            lines = p.read_text(encoding="utf-8").splitlines()
            # Comment test runs on the STRIPPED line, so indented '#' comments
            # are excluded too (previously only column-0 '#' was a comment).
            stripped = [line.strip() for line in lines]
            raw = [line for line in stripped if line and not line.startswith("#")]
        else:
            raw = [str(p)]
    else:
        video_exts = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm"}
        raw = [str(f) for f in p.rglob("*") if f.suffix.lower() in video_exts]

    seen: set[str] = set()
    deduped = []
    for item in raw:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def resolve_bulk_tenant_id(tenant_id: Optional[str] = None) -> Optional[str]:
    """Require an explicit tenant_id when governed evidence intake is enabled (OPEN-ENG-05)."""
    candidate = (
        tenant_id
        if isinstance(tenant_id, str)
        else (os.environ.get("INGEST_TENANT_ID") or os.environ.get("TENANT_ID") or "")
    )
    resolved = candidate.strip() if isinstance(candidate, str) else ""
    governed = bool(
        getattr(settings, "canonical_evidence_document_intake_enabled", False)
        or getattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
        or os.environ.get("REQUIRE_TENANT_ID", "").strip().lower() in {"1", "true", "yes"}
    )
    if governed and not resolved:
        raise ValueError(
            "Explicit tenant_id (--tenant-id or INGEST_TENANT_ID) is required for governed bulk ingestion"
        )
    return resolved or None


async def bulk_ingest_async(
    sources: list[str],
    *,
    workers: int = 2,
    batch_size: int = 25,
    dry_run: bool = False,
    max_accuracy: bool = True,
    enable_okf: bool = False,
    tenant_id: Optional[str] = None,
    corpus_id: Optional[str] = None,
) -> dict[str, Any]:
    """Master asynchronous bulk ingestion orchestrator."""
    resolved_tenant_id = resolve_bulk_tenant_id(tenant_id)
    if not resolved_tenant_id:
        raise ValueError("Explicit tenant_id is required for bulk ingestion")
    resolved_corpus_id = (
        corpus_id
        if isinstance(corpus_id, str)
        else (os.environ.get("INGEST_CORPUS_ID") or os.environ.get("DEFAULT_CORPUS_ID") or "")
    ).strip()
    if not resolved_corpus_id:
        raise ValueError("Explicit corpus_id (--corpus-id or INGEST_CORPUS_ID) is required")
    if not settings.canonical_evidence_timed_caption_intake_enabled:
        raise ValueError("Bulk ingestion requires governed timed-caption intake")
    if enable_okf:
        raise ValueError("Bulk OKF extraction is unsupported in governed intake")
    if any(not canonical_governed_video_id(src) for src in sources):
        raise ValueError("Bulk ingestion supports only individual governed YouTube video URLs")
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    if workers < 1:
        raise ValueError("workers must be >= 1")
    if not sources:
        logger.warning("No valid sources provided for ingestion.")
        return {"status": "empty", "processed": 0, "failed": 0}

    logger.info("=================================================================")
    logger.info("🚀 STARTING BULK ASYNCHRONOUS INGESTION PIPELINE (SOTA 2026)")
    logger.info("   Total Sources   : %d", len(sources))
    logger.info("   Workers         : %d", workers)
    logger.info("   Dry Run         : %s", dry_run)
    logger.info("   Max Accuracy    : %s (Contextual + RAPTOR + LightRAG)", max_accuracy)
    logger.info("   OKF Extraction  : %s (5-Node Transformation Arcs)", enable_okf)
    logger.info("=================================================================")

    if dry_run:
        for idx, src in enumerate(sources, 1):
            logger.info("  [dry-run %d/%d] Would ingest: %s", idx, len(sources), src)
        return {"status": "dry_run", "total": len(sources)}

    checkpoint = IngestionCheckpoint(filepath=str(STATE_FILE))
    # Lock namespace must follow the supplied tenant, never ambient task context.
    checkpoint.tenant_id = resolved_tenant_id
    if not checkpoint.redis_client:
        return {
            "status": "failed",
            "stats": {"succeeded": 0, "skipped": 0, "failed": len(sources), "okf_queued": 0},
            "results": [
                {"source": src, "status": "error", "error": "lock_store_unavailable"}
                for src in sources
            ],
        }
    okf_tasks: list[asyncio.Task] = []

    # NOTE: the Supabase-URL / EMBEDDING_BACKEND / RERANKER_BACKEND env
    # defaults now live at module init (before `from app.config import
    # settings`) — see the top of this file and production-audit finding
    # bulk-ingest-env-hoist. Setting them here arrived too late: `settings`
    # (and its embedding_backend/reranker_backend fields) was already built.

    # Ingestion throughput optimization: elevate RPM limit for bulk operations
    rpm_limit = int(os.environ.get("OPENROUTER_RPM_LIMIT", "120"))

    # Instantiate services
    qdrant_svc = QdrantService()
    embedder_svc = EmbeddingService()
    llm_provider = (
        getattr(settings, "llm_provider", None) or os.environ.get("LLM_PROVIDER", "openrouter")
    ).lower()
    if llm_provider in ("sarvam", "sarvam_cloud"):
        from services.sarvam_service import SarvamCloudService

        llm_svc = SarvamCloudService()
        logger.info("Using SarvamCloudService as LLM provider for ingestion")
    else:
        llm_svc = OpenRouterService()
        llm_svc._rpm_limit = rpm_limit
        logger.info("Using OpenRouterService as LLM provider for ingestion")

    # --- Neo4j driver (for ontology/entity writes via write_extraction_to_neo4j) ---
    _neo4j_driver = None
    try:
        neo4j_uri = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
        neo4j_pass = os.environ["NEO4J_PASSWORD"]  # no shared default credential
        _neo4j_driver = _neo4j_lib.GraphDatabase.driver(neo4j_uri, auth=("neo4j", neo4j_pass))
        logger.info("Neo4j driver connected for ontology writes")
    except Exception as _e:
        logger.warning("Neo4j unavailable — graph writes disabled: %s", _e)

    # --- LightRAG service (dual-level graph+vector index) ---
    _lightrag_svc = None
    try:
        from services.lightrag_service import LightRAGService

        _lightrag_svc = LightRAGService()
        logger.info("LightRAG service ready for ingestion")
    except Exception as _e:
        logger.warning("LightRAG unavailable — KG layer skipped: %s", _e)

    pipeline = IngestionPipeline(
        qdrant_service=qdrant_svc,
        embedding_service=embedder_svc,
        ollama_service=llm_svc,
        neo4j_driver=_neo4j_driver,
        lightrag_service=_lightrag_svc,
        corpus_id=resolved_corpus_id,
    )

    # Lower RAPTOR cluster_size: default 8 skips short discourses (3-5 chunks)
    if hasattr(pipeline, "_raptor") and pipeline._raptor is not None:
        pipeline._raptor._cluster_size = 3
        logger.info("RAPTOR cluster_size -> 3 (enables short-video tree build)")

    # 2026-09-05: a small local Ollama model (e.g. qwen2.5:1.5b) is fine for
    # transcript correction but unreliable as a quality JUDGE — live-observed
    # rejecting genuine doctrine as "gibberish" at a 0% pass rate. Swap ONLY
    # the audit LLM to Sarvam Cloud when AUDIT_LLM_PROVIDER=sarvam_cloud is
    # set, leaving correction (the bulk of the token volume) on the free
    # local model. DataQualityGate/self._auditor is a plain post-construction
    # attribute (ingest/pipeline.py), same pattern as the RAPTOR override above.
    if os.environ.get("AUDIT_LLM_PROVIDER", "").strip().lower() in ("sarvam_cloud", "sarvam"):
        try:
            from ingest.quality_gate import DataQualityGate
            from services.sarvam_service import SarvamCloudService

            sarvam_svc = SarvamCloudService()
            pipeline._auditor = DataQualityGate(
                llm_service=sarvam_svc,
                quality_threshold=getattr(pipeline._auditor, "_threshold", 65),
                enabled=True,
            )
            logger.info("Quality-gate audit LLM -> Sarvam Cloud (correction stays on local Ollama)")
        except Exception as _e:
            logger.warning(f"Could not switch audit LLM to Sarvam Cloud, keeping local: {_e}")

    semaphore = asyncio.Semaphore(workers)
    stats = {"succeeded": 0, "skipped": 0, "failed": 0, "okf_queued": 0}
    scan_failures: list[dict[str, Any]] = []

    # Always replay the canonical registration: only fetched content establishes its
    # version. A URL checkpoint or an unrelated Qdrant point cannot prove freshness.
    batch_tasks_args = []
    truncated_scan = len(sources) > batch_size
    for idx, src in enumerate(sources[:batch_size], 1):
        video_id = canonical_governed_video_id(src)
        scope = json.dumps(
            [resolved_tenant_id, resolved_corpus_id, video_id], separators=(",", ":")
        )
        lock_key = "bulk-governed-v1:" + hashlib.sha256(scope.encode()).hexdigest()
        if not checkpoint.acquire_lock(lock_key):
            stats["failed"] += 1
            scan_failures.append(
                {
                    "source": src,
                    "status": "deferred",
                    "error": "source_claimed_or_lock_store_unavailable",
                }
            )
            continue
        # Dispatch only the canonical watch URL rebuilt from the validated ID: the
        # original may carry list=/index= and the loader would fan out to the whole
        # playlist while this run holds a single-video lease.
        batch_tasks_args.append((f"https://www.youtube.com/watch?v={video_id}", idx, lock_key))

    if not batch_tasks_args:
        if scan_failures:
            return {"status": "failed", "stats": stats, "results": scan_failures}
        logger.info("🎉 All %d sources are already processed and checkpointed!", len(sources))
        return {"status": "complete", "stats": stats, "results": []}

    logger.info(
        "📦 Scheduled batch of %d unprocessed sources (out of %d total)",
        len(batch_tasks_args),
        len(sources),
    )

    async def ingest_one(src: str, idx: int, lock_key: str) -> dict[str, Any]:
        async with semaphore:
            start_t = time.time()
            logger.info("  [%d/%d] ▶ Ingesting source: %s", idx, len(sources), src)

            try:
                tenant_kw = {"tenant_id": resolved_tenant_id} if resolved_tenant_id else {}
                if src.startswith("http://") or src.startswith("https://"):
                    res = await pipeline.ingest_url(
                        src,
                        max_accuracy=max_accuracy,
                        on_progress=lambda msg, pct: logger.debug(
                            "   [%s] (%3.0f%%) %s", src, pct * 100, msg
                        ),
                        **tenant_kw,
                    )
                else:
                    res = await pipeline.ingest_file(
                        src,
                        max_accuracy=max_accuracy,
                        on_progress=lambda msg, pct: logger.debug(
                            "   [%s] (%3.0f%%) %s", src, pct * 100, msg
                        ),
                        **tenant_kw,
                    )

                status = res.get("status", "unknown")
                elapsed = time.time() - start_t

                if status == "success":
                    stats["succeeded"] += 1

                    chunks = res.get("chunks_indexed", 0)
                    summaries = res.get("summaries_created", 0)
                    logger.info(
                        "  [%d/%d] ✅ Success (%0.1fs) — Chunks: %d, RAPTOR Summaries: %d — %s",
                        idx,
                        len(sources),
                        elapsed,
                        chunks,
                        summaries,
                        src,
                    )

                    # Trigger OKF 5-Node Transformation Arc extraction
                    if enable_okf:
                        video_id = None
                        src_host = (urlparse(src).hostname or "").lower() if src else ""
                        if src_host in (
                            "youtube.com",
                            "youtu.be",
                            "www.youtube.com",
                        ) or src_host.endswith(".youtube.com"):
                            from ingest.youtube_loader import extract_video_id

                            video_id = extract_video_id(src)

                        if video_id:
                            try:
                                okf_task = asyncio.create_task(_okf_extract_for_video(video_id))
                                okf_tasks.append(okf_task)
                                stats["okf_queued"] += 1
                                logger.info(
                                    "         └─ OKF 5-Node Arc extraction queued for video: %s",
                                    video_id,
                                )
                            except Exception as okf_err:
                                logger.warning("         └─ OKF dispatch note: %s", okf_err)

                    return {
                        "source": src,
                        "status": "success",
                        "chunks": chunks,
                        "summaries": summaries,
                    }
                else:
                    stats["failed"] += 1
                    msg = res.get("message", "Unknown error")
                    logger.error(
                        "  [%d/%d] ❌ Rejected/Failed (%0.1fs): %s — %s",
                        idx,
                        len(sources),
                        elapsed,
                        msg,
                        src,
                    )
                    return {"source": src, "status": "failed", "error": msg}

            except Exception as e:
                stats["failed"] += 1
                elapsed = time.time() - start_t
                logger.error(
                    "  [%d/%d] ❌ Error (%0.1fs): %s — %s", idx, len(sources), elapsed, e, src
                )
                return {"source": src, "status": "error", "error": str(e)}
            finally:
                # F-ING-1: acquire_lock() at line ~233 was never paired with a
                # release_lock(), so the 900s TTL was the only way a source's
                # reservation ever cleared — wedging every same-process retry
                # of a failed/errored source for up to 15 minutes even though
                # this worker is still alive and knows it's done with it.
                # release_lock() is itself best-effort (self-expires via TTL
                # on failure, see its docstring), so this cannot raise past
                # the ingest result above.
                await asyncio.to_thread(checkpoint.release_lock, lock_key)
                import gc

                gc.collect()

    tasks = [ingest_one(src, idx, lock_key) for src, idx, lock_key in batch_tasks_args]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for index, result in enumerate(results):
        if isinstance(result, BaseException):
            stats["failed"] += 1
            results[index] = {
                "source": batch_tasks_args[index][0],
                "status": "error",
                "error": "worker_failed_before_completion",
            }

    if okf_tasks:
        okf_results = await asyncio.gather(*okf_tasks, return_exceptions=True)
        okf_ok = sum(1 for r in okf_results if not isinstance(r, Exception))
        logger.info("   OKF Completed: %d / %d", okf_ok, len(okf_tasks))

    logger.info("=================================================================")
    logger.info("🏁 BATCH COMPLETED — RECYCLING MEMORY")
    logger.info("   Succeeded in Batch : %d", stats["succeeded"])
    logger.info("   Skipped in Scan    : %d", stats["skipped"])
    logger.info("   Failed/Filtered    : %d", stats["failed"])
    logger.info("   OKF Queued         : %d", stats["okf_queued"])
    logger.info("=================================================================")

    # §26.4.5 (no silent partial success): any failed source makes the run non-"complete".
    # "failed" = nothing succeeded; "partial_failure" = mixed. Truncated scans stay "partial"
    # (main() loops on that one) and the failure counts are still reported in stats.
    if truncated_scan:
        status = "partial"
    elif stats["failed"] and not stats["succeeded"]:
        status = "failed"
    elif stats["failed"]:
        status = "partial_failure"
    else:
        status = "complete"
    if truncated_scan:
        logger.warning(
            "⚠ Source scan stopped at batch_size=%d — %d source(s) after '%s' "
            "were not examined in this run. Status reported as 'partial'.",
            batch_size,
            len(sources) - idx,
            src,
        )
    return {
        "status": status,
        "stats": stats,
        "results": scan_failures + results,
        "scheduled": len(batch_tasks_args),
        "total_sources": len(sources),
        "scan_truncated": truncated_scan,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="SOTA Bulk Asynchronous Video & Document Ingestion",
        epilog=(
            "Exit codes: 0 all sources ingested/skipped; 1 every source failed, or the batch "
            "was incomplete; 2 missing tenant/usage error; 3 mixed (some sources succeeded, "
            "some failed)."
        ),
    )
    parser.add_argument("--input", help="Directory or text file containing URLs/files")
    parser.add_argument("--url", help="Single video or article URL to ingest")
    parser.add_argument("--workers", type=int, default=2, help="Concurrent workers")
    parser.add_argument(
        "--batch-size", type=int, default=25, help="Batch size before memory recycling"
    )
    parser.add_argument("--dry-run", action="store_true", help="List sources without ingesting")
    parser.add_argument(
        "--disable-okf", action="store_true", help="Retained for compatibility; OKF is disabled"
    )
    parser.add_argument(
        "--tenant-id",
        type=str,
        default=None,
        help="Explicit tenant_id for governed ingestion (or set INGEST_TENANT_ID)",
    )
    parser.add_argument(
        "--corpus-id", default=None, help="Explicit corpus ID (or INGEST_CORPUS_ID)"
    )
    args = parser.parse_args()

    try:
        resolved_tenant = resolve_bulk_tenant_id(args.tenant_id)
    except ValueError as exc:
        print(f"Error: {exc}")
        sys.exit(2)

    sources = discover_inputs(args.input, args.url)
    if not sources:
        print("Error: Please provide --input <file_or_dir> or --url <url>")
        sys.exit(1)
    if any(not canonical_governed_video_id(src) for src in sources):
        print("Error: Bulk ingestion supports only individual governed YouTube video URLs")
        sys.exit(2)

    # Advance through fixed slices; replaying a URL must not cause the next
    # round to restart at the first slice or suppress source corrections.
    if args.batch_size < 1:
        print("Error: --batch-size must be >= 1")
        sys.exit(1)
    max_rounds = max(1, -(-len(sources) // args.batch_size) + 1)
    result: dict[str, Any] = {}
    final_status = "unknown"
    ok_total = failed_total = 0  # across rounds: a failure in round 1 must not vanish in round 2
    for _round in range(1, max_rounds + 1):
        try:
            result = asyncio.run(
                bulk_ingest_async(
                    sources[(_round - 1) * args.batch_size : _round * args.batch_size],
                    workers=args.workers,
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                    enable_okf=False,
                    tenant_id=resolved_tenant,
                    corpus_id=args.corpus_id,
                )
            )
        except ValueError as exc:
            print(f"Error: {exc}")
            sys.exit(2)
        final_status = str(result.get("status", "unknown"))
        round_stats = result.get("stats", {})
        ok_total += round_stats.get("succeeded", 0)
        failed_total += round_stats.get("failed", 0)
        if final_status not in ("complete", "dry_run"):
            break
        if _round * args.batch_size >= len(sources):
            break
    else:
        # Loop exhausted while still partial: the remainder genuinely was not
        # handled (e.g. sources that keep failing re-queue every round).
        pass

    if failed_total and final_status in ("complete", "partial", "partial_failure", "failed"):
        final_status = "partial_failure" if ok_total else "failed"
    if final_status not in ("complete", "dry_run", "empty"):
        stats = result.get("stats", {})
        print(
            f"Status: {final_status} — scheduled {result.get('scheduled', 0)} "
            f"of {len(sources)} sources "
            f"({stats.get('succeeded', 0)} succeeded, "
            f"{stats.get('failed', 0)} failed, "
            f"{stats.get('skipped', 0)} skipped); "
            f"totals over all rounds: {ok_total} succeeded, {failed_total} failed; "
            f"re-run to process the remainder."
        )
        sys.exit(3 if final_status == "partial_failure" else 1)
