"""Book (PDF/PageIndex-JSON) ingestion -- Qdrant + LightRAG + OKF, Railway-native.

Runs inside the deployed celery-worker (internal-network access to Neo4j/Qdrant),
unlike scripts/ingestion/bulk_ingest_async.py's ingest_book_to_qdrant which is a
host-side, Qdrant-only script for ad-hoc runs against the public Qdrant proxy.
Both flatten the same PageIndex tree shape; kept separate rather than shared
because they run in different execution contexts (host script vs. deployed
worker) and evolve independently -- see book_ingest_task in tasks/ingest_tasks.py
for the Celery entrypoint that calls this module.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any

from ingest.chunker_protocol import get_chunker

logger = logging.getLogger(__name__)

BOOK_SOURCE_NAME = "The_Four_Sacred_Secrets.pdf"
LIGHTRAG_CHUNK_SIZE = 1500

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?\u0964\n])\s+")


def flatten_book_structure(structure: list[dict]) -> list[dict]:
    """Flatten a PageIndex chapter tree into (text, metadata) chunks.

    Uses the same boundary-aware chunker + contextual headers as the standard
    ingestion pipeline (ingest/pipeline.py, use_boundary_chunker) instead of
    the legacy RecursiveCharacterTextSplitter -- sentence/verse-boundary-aware,
    not a raw character-count cut mid-sentence.

    Dedupes globally by content hash: PageIndex sometimes repeats a
    subsection's full text inside its parent section's text field
    (2026-08-15 audit: 236/1196 chunks, 19.7%, were exact parent/child
    duplicates). Every chunk carries source_type/language/tags so it is
    visible to every optional Qdrant search filter, not just the ones that
    happen to be unset for a given query.

    Deliberately stays CLS-pooled (plain EmbeddingService.encode_batch, not
    encode_late_chunked) to match every video that lands in the same
    collection via the standard pipeline -- see ingest_book()'s docstring for
    why mixing pooling modes within one collection is a correctness bug, not
    an upgrade.
    """

    seen_hashes: set[str] = set()
    chunks: list[dict] = []

    def _dedup_append(text: str, header: str, metadata: dict) -> None:
        body_hash = hashlib.md5(text.strip().encode(), usedforsecurity=False).hexdigest()
        if body_hash in seen_hashes:
            return
        seen_hashes.add(body_hash)
        chunks.append({"text": header + text, "metadata": metadata})

    parent_counter = 0

    def _walk(nodes: list[dict], parent_title: str = "", cluster_id: int = 1) -> None:
        nonlocal parent_counter
        for node in nodes:
            title = node.get("title", "")
            context_title = (
                f"{parent_title} > {title}" if parent_title and title else (title or parent_title)
            )
            text = (node.get("text") or "").strip()
            summary = (node.get("summary") or "").strip()

            if text:
                import unicodedata

                text = unicodedata.normalize("NFC", text)
                try:
                    from services.doctrine_terms import apply_corrections

                    text = apply_corrections(text)
                except Exception:
                    pass

                # DE-1.2: Deterministic parent_id based on source and parent_index
                parent_id = str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"{BOOK_SOURCE_NAME}:{parent_counter}")
                )
                parent_id_scheme = "deterministic_v1"
                header = f"[Source: {BOOK_SOURCE_NAME} | Chapter: {context_title}]\n"

                # DE-1.1: Unified Chunker Protocol (boundary_v1:1200/1)
                chunker = get_chunker("boundary", target_size=1200, overlap_sentences=1)
                boundary_chunks = chunker.chunk(text, parent_index=parent_counter)

                for c_obj in boundary_chunks:
                    child_text = (
                        c_obj.text.split("]\n", 1)[-1] if c_obj.text.startswith("[") else c_obj.text
                    )
                    _dedup_append(
                        child_text,
                        header,
                        {
                            "source_url": BOOK_SOURCE_NAME,
                            "title": context_title,
                            "speaker": "Sri Preethaji & Sri Krishnaji",
                            "topic": "Spiritual",
                            "content_type": "book",
                            "source_type": "book",
                            "language": "en",
                            "tags": ["general"],
                            "raptor_level": 0,
                            "cluster_id": cluster_id,
                            "node_id": node.get("node_id", ""),
                            "page_range": f"{node.get('start_index', '?')}-{node.get('end_index', '?')}",
                            "parent_id": parent_id,
                            "parent_index": parent_counter,
                            "parent_id_scheme": parent_id_scheme,
                            "chunker_version": c_obj.chunker_version,
                            "parent_text": text,
                            "is_child": True,
                        },
                    )
                parent_counter += 1

            if summary:
                import unicodedata

                summary = unicodedata.normalize("NFC", summary)
                try:
                    from services.doctrine_terms import apply_corrections

                    summary = apply_corrections(summary)
                except Exception:
                    pass

                header = f"[Source: {BOOK_SOURCE_NAME} | Chapter Summary: {context_title}]\n"
                _dedup_append(
                    summary,
                    header,
                    {
                        "source_url": BOOK_SOURCE_NAME,
                        "title": f"Summary: {context_title}",
                        "speaker": "Sri Preethaji & Sri Krishnaji",
                        "topic": "Spiritual",
                        "content_type": "summary",
                        "source_type": "book",
                        "language": "en",
                        "tags": ["general"],
                        "raptor_level": 1,
                        "cluster_id": cluster_id,
                        "node_id": node.get("node_id", ""),
                    },
                )

            if node.get("nodes"):
                _walk(node["nodes"], parent_title=context_title, cluster_id=cluster_id)
            cluster_id += 1

    _walk(structure)
    for i, chunk in enumerate(chunks):
        chunk["metadata"]["chunk_index"] = i
    return chunks


def _full_text(structure: list[dict]) -> str:
    parts: list[str] = []
    for node in structure:
        parts.append(node.get("text", ""))
        parts.append(node.get("summary", ""))
        if node.get("nodes"):
            parts.append(_full_text(node["nodes"]))
    full = "\n".join(p for p in parts if p)
    import unicodedata

    full = unicodedata.normalize("NFC", full)
    try:
        from services.doctrine_terms import apply_corrections

        return apply_corrections(full)
    except Exception:
        return full


def _chunk_text(text: str, size: int = LIGHTRAG_CHUNK_SIZE) -> list[str]:
    """Split text into <=size chunks on sentence boundaries (stdlib only).

    Sentences (split on . ! ? \u0964 and newlines) are packed greedily so no chunk
    cuts mid-sentence. A single over-long sentence falls back to a hard cut so
    chunks stay bounded.
    """
    if not text:
        return [text]
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(text) if s]
    if not sentences:
        return [text]
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        while len(sentence) > size:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(sentence[:size])
            sentence = sentence[size:]
        if not sentence:
            continue
        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) <= size:
            current = candidate
        else:
            chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)
    return chunks or [text]


async def ingest_book(json_path: str, collection: str) -> dict[str, Any]:
    """Ingest the book into Qdrant (given collection) + LightRAG, then queue OKF.

    Returns a summary dict: {chunks_indexed, lightrag_chunks_ok, lightrag_chunks_failed}.
    """
    from app.config import settings

    if (
        settings.canonical_evidence_document_intake_enabled
        or settings.canonical_evidence_timed_caption_intake_enabled
    ):
        raise RuntimeError(
            "Legacy book ingestion is disabled while canonical evidence intake is enabled; "
            "use a governed intake path"
        )

    import time as _time

    from app.dependencies import get_container
    from app.telemetry_db import log_ingestion_run
    from services.embedding_service import get_embedding_service
    from services.qdrant_service import QdrantService
    from services.text_quality_filter import find_artifact, select_clean

    run_id = str(uuid.uuid4())
    start_ts = _time.time()
    try:
        path = Path(json_path)
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        structure = data.get("structure", [])
        if not structure:
            raise ValueError(f"No 'structure' array in {json_path}")

        chunks = flatten_book_structure(structure)
        logger.info("book_ingest: flattened %d deduped chunks from %s", len(chunks), json_path)

        qdrant = QdrantService(collection=collection)
        qdrant.init_collection()
        embeddings = get_embedding_service()

        batch_size = 20
        # Count what actually reached Qdrant: the quality gate below drops chunks,
        # and reporting len(chunks) hid that loss (§26.4.5).
        upserted_chunks = 0
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i : i + batch_size]
            texts = [c["text"] for c in batch]
            metadatas = [c["metadata"] for c in batch]
            # Ingestion safety invariant (L-INGEST-1): quality-gate every chunk
            # before embedding so artifacts never reach Qdrant. Parallel arrays
            # stay aligned via keep-indices filtering.
            _keep, _rejected = select_clean(texts)
            if _rejected:
                # X40 / row 26.4.5: persist before dropping (raises if the ledger is down).
                from ingest.quality_gate import arecord_gate_rejections

                await arecord_gate_rejections(
                    json_path, "book_ingest", [(i, art, prev) for i, art, prev in _rejected]
                )
                logger.warning(
                    "book_ingest: rejected %d/%d Qdrant chunks failing quality gate. First: %r",
                    len(_rejected),
                    len(texts),
                    _rejected[0][1],
                )
                texts = [texts[k] for k in _keep]
                metadatas = [metadatas[k] for k in _keep]
            if not texts:
                continue
            encoded = embeddings.encode_batch(texts)
            qdrant.upsert_chunks(
                texts=texts,
                vectors=encoded["dense"],
                metadatas=metadatas,
                sparse_vectors=encoded["sparse"],
            )
            upserted_chunks += len(texts)
        logger.info(
            "book_ingest: %d/%d chunks upserted to %s", upserted_chunks, len(chunks), collection
        )
        if upserted_chunks == 0:
            # Nothing indexed is a failure, not an empty success.
            raise ValueError(f"book_ingest: no chunks passed the quality gate for {json_path}")

        container = get_container()
        lightrag_ok, lightrag_failed = 0, 0
        if container.lightrag:
            try:
                await container.lightrag.initialize()
            except Exception as e:
                logger.warning("book_ingest: LightRAG init degraded: %s", e)

            full_text = _full_text(structure)
            for i, piece in enumerate(_chunk_text(full_text)):
                # Ingestion safety invariant (L-INGEST-1): gate every piece before
                # graph ingestion; rejected pieces count as failed (absent from graph).
                artifact = find_artifact(piece)
                if artifact is not None:
                    from ingest.quality_gate import arecord_gate_rejections

                    await arecord_gate_rejections(
                        json_path, "book_ingest_lightrag", [(i, str(artifact), piece[:80])]
                    )
                    lightrag_failed += 1
                    logger.warning(
                        "book_ingest: rejecting LightRAG chunk %d failing quality gate: %r",
                        i,
                        artifact,
                    )
                    continue
                try:
                    await container.lightrag.ainsert(
                        f"[Source: {BOOK_SOURCE_NAME}]\n{piece}",
                        file_paths=[BOOK_SOURCE_NAME],
                        timeout=180.0,
                    )
                    lightrag_ok += 1
                except Exception as e:
                    lightrag_failed += 1
                    logger.error("book_ingest: LightRAG chunk %d failed: %s", i, e)
        else:
            logger.info("book_ingest: LightRAG service inactive, skipping graph extraction")

        okf_status = "skipped"
        try:
            from scripts.extract_okf_from_stores import extract_okf

            await extract_okf(target_video_id=BOOK_SOURCE_NAME, auto_approve=False)
            okf_status = "queued_for_review"
        except Exception as e:
            okf_status = "failed"
            logger.warning("book_ingest: OKF extraction failed (non-fatal): %s", e)

        # Why: quality-gate drops are intended behaviour (L-INGEST-1), not failures, so
        # they must not flip the book to partial (the job would read failed). They stay
        # visible via chunks_dropped; Qdrant write failures raise earlier, so partial is
        # reserved for graph (LightRAG) pieces that failed.
        dropped_chunks = len(chunks) - upserted_chunks
        norm_status = "partial" if lightrag_failed > 0 else "ok"
        try:
            await log_ingestion_run(
                {
                    "id": run_id,
                    "source": BOOK_SOURCE_NAME,
                    "chunks_added": upserted_chunks,
                    "embedding_model": getattr(settings, "embedding_model", None),
                    "duration_ms": int((_time.time() - start_ts) * 1000),
                    "status": norm_status,
                    "error_log": (
                        f"lightrag_chunks_failed={lightrag_failed} chunks_dropped={dropped_chunks}"
                        if norm_status == "partial"
                        else None
                    ),
                }
            )
        except (RuntimeError, OSError, ValueError, TypeError) as telemetry_err:
            logger.debug("log_ingestion_run failed for book_ingest (non-fatal): %s", telemetry_err)

        return {
            "status": "partial" if norm_status == "partial" else "success",
            "chunks_indexed": upserted_chunks,
            "chunks_dropped": dropped_chunks,
            "lightrag_chunks_ok": lightrag_ok,
            "lightrag_chunks_failed": lightrag_failed,
            "okf_status": okf_status,
        }
    except Exception as exc:
        try:
            await log_ingestion_run(
                {
                    "id": run_id,
                    "source": BOOK_SOURCE_NAME,
                    "chunks_added": 0,
                    "embedding_model": getattr(settings, "embedding_model", None),
                    "duration_ms": int((_time.time() - start_ts) * 1000),
                    "status": "failed",
                    "error_log": str(exc)[:500],
                }
            )
        except (RuntimeError, OSError, ValueError, TypeError) as telemetry_err:
            logger.debug("log_ingestion_run failed for book_ingest (non-fatal): %s", telemetry_err)
        raise


if __name__ == "__main__":
    import sys

    sample_structure = [
        {
            "node_id": "1",
            "title": "Chapter A",
            "text": "This is the parent chapter body text repeated below.",
            "nodes": [
                {
                    "node_id": "1.1",
                    "title": "Subsection",
                    # Deliberately duplicates the parent's text to exercise dedup.
                    "text": "This is the parent chapter body text repeated below.",
                }
            ],
        }
    ]
    result = flatten_book_structure(sample_structure)
    body_texts = [c["text"].split("]\n", 1)[-1] for c in result]
    assert len(body_texts) == len(set(body_texts)), "dedup failed: duplicate body text survived"
    for c in result:
        assert c["metadata"]["source_type"] == "book"
        assert c["metadata"]["language"] == "en"
        assert c["metadata"]["tags"] == ["general"]
    print(f"book_ingest self-check OK -- {len(result)} chunk(s), no duplicates, full metadata")
    sys.exit(0)
