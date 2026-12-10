"""
Federated Multi-DataSource Ingestion Engine (Phase 7)
- Pluggable SourceAdapters: YouTubeAdapter, PDFDoctrineAdapter, AudioArchiveAdapter, WhatsAppReflectionAdapter, OKFStagingAdapter.
- Invariant X40 rights stamping: domain_rights_status comes from the curated rights
  register (``resolve_source_rights_status``); an unmapped source is ``unverified``,
  never ``licensed``. ``chunker_version`` names the adapter's real output.
- Atomic Dual-Write Coordinator: Qdrant (dense/sparse vectors) + Memgraph (relational ontology, Zero Neo4j!).
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from typing import Any

from app.config import settings
from ingest.connector_contract import UNSUPPORTED, assert_connector_contract

logger = logging.getLogger(__name__)

# X40: rights status is a register lookup, never an adapter constant. ``unverified`` is
# a legal ingest stamp (retrieval excludes it); ``revoked``/missing is refused pre-write.
_INGESTIBLE_RIGHTS = frozenset({"licensed", "unverified"})


def _resolved_domain_rights(item: dict[str, Any], **kwargs: Any) -> str:
    """Stamp the curated-rights status for one raw item (X40).

    ``redis``/``postgres`` are not sources of truth here: the status comes from the
    rights register via :func:`resolve_source_rights_status`. A source with no
    register identity resolves to ``unverified``.
    """
    from services.qdrant.indexer import resolve_source_rights_status

    source_url = str(item.get("source_url") or kwargs.get("source_url") or "").strip()
    video_id = str(item.get("video_id") or kwargs.get("video_id") or "").strip()
    return resolve_source_rights_status(source_url, video_id or None)


def assert_chunks_ingestible(chunks: list[dict[str, Any]]) -> None:
    """X40 pre-write quality/rights gate: a real raise (an assert is stripped under -O)."""
    for c in chunks:
        status = (c.get("metadata") or {}).get("domain_rights_status")
        if status not in _INGESTIBLE_RIGHTS:
            raise ValueError(
                f"Invariant X40 rights stamping violated: {status!r} is not ingestible"
            )


class SourceAdapter(ABC):
    """Abstract base class for all data source adapters in the federated engine."""

    @abstractmethod
    def fetch(self, source_ref: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Fetch raw content and metadata from the source."""
        pass

    @abstractmethod
    def parse_and_chunk(
        self, raw_items: list[dict[str, Any]], **kwargs: Any
    ) -> list[dict[str, Any]]:
        """Parse raw items into normalized chunks adhering to chunker grammar."""
        pass

    def lifecycle_contract(self) -> dict[str, Any]:
        """Declare every connector lifecycle step (ingest/connector_contract.py).

        Why declared, not inferred: the audit found steps scattered across the engine and
        indexer; each is either mapped to the real callable or explicitly UNSUPPORTED.
        Subclasses override only where they genuinely differ.
        """
        return {
            "discover": UNSUPPORTED(
                "adapters take an explicit source_ref; discovery is the read-only "
                "scripts/ops inventory tooling"
            ),
            "authorize": UNSUPPORTED(
                "no per-source authz here; gated by the engine's canonical-intake refusal "
                "and the X40 rights stamp"
            ),
            "identity": _resolved_domain_rights,  # register identity (source_url/video_id)
            "acquire": self.fetch,
            "metadata_version": self.parse_and_chunk,  # stamps source_type, chunker_version
            "hash": UNSUPPORTED(
                "adapters compute no content hash; transcript_hash/source_text_hash belong "
                "to the verbatim/indexer lane"
            ),
            "normalize": self.parse_and_chunk,
            "segment": self.parse_and_chunk,  # 1 raw item -> 1 chunk; no sentence segmenter
            "quality": assert_chunks_ingestible,  # X40 pre-write gate
            "register": UNSUPPORTED(
                "writes are engine-owned (FederatedDataSourceIngestionEngine.ingest_source)"
            ),
            "project": UNSUPPORTED(
                "Memgraph projection is engine-owned (ingest_source dual-write)"
            ),
            "failure": UNSUPPORTED(
                "adapters raise; no retry/dead-letter. The engine surfaces failures loudly"
            ),
        }


class YouTubeAdapter(SourceAdapter):
    """Adapter for YouTube videos and subtitles."""

    def fetch(self, source_ref: str, **kwargs: Any) -> list[dict[str, Any]]:
        if not isinstance(source_ref, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", source_ref):
            raise ValueError("YouTube source must be an 11-character video ID")
        # The downstream caption and media loaders do not enforce destination
        # policy at connection time, including redirects and caption URLs.
        raise RuntimeError("Federated YouTube fetching is disabled pending isolated egress")

    def parse_and_chunk(
        self, raw_items: list[dict[str, Any]], **kwargs: Any
    ) -> list[dict[str, Any]]:
        chunks = []
        for item in raw_items:
            text = item.get("text", "")
            title = item.get("title", "YouTube Discourse")
            chunks.append(
                {
                    "content": text,
                    "metadata": {
                        "source_type": "youtube",
                        "title": title,
                        "source_url": item.get("source_url", ""),
                        "domain_rights_status": _resolved_domain_rights(item, **kwargs),
                        "chunker_version": kwargs.get("chunker_version", "v2.4-adaptive"),
                        "modality": "video",
                    },
                }
            )
        return chunks

    def lifecycle_contract(self) -> dict[str, Any]:
        c = super().lifecycle_contract()
        c["authorize"] = UNSUPPORTED("fetch disabled pending isolated egress (SSRF policy)")
        return c


class PDFDoctrineAdapter(SourceAdapter):
    """Adapter for PDF books and discourse transcripts."""

    def fetch(self, source_ref: str, **kwargs: Any) -> list[dict[str, Any]]:
        from ingest.book_ingest import parse_book_pdf

        text_content = parse_book_pdf(source_ref) if isinstance(source_ref, (str, bytes)) else ""
        return [{"content": text_content, "source_ref": source_ref}]

    def parse_and_chunk(
        self, raw_items: list[dict[str, Any]], **kwargs: Any
    ) -> list[dict[str, Any]]:
        chunks = []
        for item in raw_items:
            content = item.get("content", "")
            chunks.append(
                {
                    "content": content,
                    "metadata": {
                        "source_type": "pdf_doctrine",
                        "source_ref": item.get("source_ref", ""),
                        "domain_rights_status": _resolved_domain_rights(item, **kwargs),
                        "chunker_version": kwargs.get("chunker_version", "v2.4-adaptive"),
                        "modality": "text",
                    },
                }
            )
        return chunks


class AudioArchiveAdapter(SourceAdapter):
    """Adapter for high-res WAVs with ECAPA diarization."""

    def fetch(self, source_ref: str, **kwargs: Any) -> list[dict[str, Any]]:
        from services.whisperx_pipeline import transcribe_with_alignment

        transcript = transcribe_with_alignment(
            "audio_archive", source_ref, hf_token=kwargs.get("hf_token")
        )
        return [{"transcript": transcript, "source_ref": source_ref}]

    def parse_and_chunk(
        self, raw_items: list[dict[str, Any]], **kwargs: Any
    ) -> list[dict[str, Any]]:
        chunks = []
        for item in raw_items:
            t_data = item.get("transcript", {})
            text = t_data.get("text", str(t_data))
            chunks.append(
                {
                    "content": text,
                    "metadata": {
                        "source_type": "audio_archive",
                        "source_ref": item.get("source_ref", ""),
                        "domain_rights_status": _resolved_domain_rights(item, **kwargs),
                        "chunker_version": kwargs.get("chunker_version", "v2.4-adaptive"),
                        "modality": "audio",
                        "diarization": "ecapa",
                    },
                }
            )
        return chunks


class WhatsAppReflectionAdapter(SourceAdapter):
    """Adapter for seeker voice notes & journal reflections."""

    def fetch(self, source_ref: str, **kwargs: Any) -> list[dict[str, Any]]:
        audio_path = kwargs.get("audio_path")
        text = kwargs.get("text")
        if audio_path:
            from services.whisper_local_service import transcribe_with_whisper

            text = transcribe_with_whisper("wa_reflection", audio_path)
        return [{"content": text, "source_ref": source_ref}]

    def parse_and_chunk(
        self, raw_items: list[dict[str, Any]], **kwargs: Any
    ) -> list[dict[str, Any]]:
        chunks = []
        for item in raw_items:
            content = item.get("content", "")
            chunks.append(
                {
                    "content": content,
                    "metadata": {
                        "source_type": "whatsapp_reflection",
                        "source_ref": item.get("source_ref", ""),
                        "domain_rights_status": _resolved_domain_rights(item, **kwargs),
                        "chunker_version": kwargs.get("chunker_version", "v2.4-adaptive"),
                        "modality": "voice_note",
                        "sadhana_journal": True,
                    },
                }
            )
        return chunks


class OKFStagingAdapter(SourceAdapter):
    """Adapter for OKF Staging markdown."""

    def fetch(self, source_ref: str, **kwargs: Any) -> list[dict[str, Any]]:
        from pathlib import Path

        path = Path(source_ref)
        content = path.read_text(encoding="utf-8") if path.exists() else str(source_ref)
        return [{"content": content, "source_ref": source_ref}]

    def parse_and_chunk(
        self, raw_items: list[dict[str, Any]], **kwargs: Any
    ) -> list[dict[str, Any]]:
        chunks = []
        for item in raw_items:
            content = item.get("content", "")
            chunks.append(
                {
                    "content": content,
                    "metadata": {
                        "source_type": "okf_staging",
                        "source_ref": item.get("source_ref", ""),
                        "domain_rights_status": _resolved_domain_rights(item, **kwargs),
                        "chunker_version": kwargs.get("chunker_version", "v2.4-adaptive"),
                        "modality": "markdown",
                    },
                }
            )
        return chunks


class FederatedDataSourceIngestionEngine:
    """
    Federated ingestion engine coordinating adapters, invariant stamping,
    and atomic dual-write (Qdrant vectors + Memgraph relational ontology).
    """

    def __init__(
        self,
        qdrant_service: Any = None,
        memgraph_driver: Any = None,
        embedder: Any = None,
    ):
        self.adapters = {
            "youtube": YouTubeAdapter(),
            "pdf_doctrine": PDFDoctrineAdapter(),
            "audio_archive": AudioArchiveAdapter(),
            "whatsapp_reflection": WhatsAppReflectionAdapter(),
            "okf_staging": OKFStagingAdapter(),
        }
        for adapter in self.adapters.values():
            assert_connector_contract(adapter)  # fail at construction, not at first ingest
        self.qdrant_service = qdrant_service
        self.memgraph_driver = memgraph_driver
        # Why: QdrantService.upsert_chunks takes precomputed vectors, so the engine
        # needs something with encode(texts) -> list[vector] (e.g. EmbeddingService).
        self.embedder = embedder

    def register_adapter(self, source_type: str, adapter: SourceAdapter) -> None:
        """Register an adapter only if it declares the full lifecycle contract."""
        assert_connector_contract(adapter)
        self.adapters[source_type] = adapter

    def ingest_source(self, source_type: str, source_ref: str, **kwargs: Any) -> dict[str, Any]:
        if (
            settings.canonical_evidence_document_intake_enabled
            or settings.canonical_evidence_timed_caption_intake_enabled
        ):
            # Protect direct callers too; fetching can itself access external or
            # private source data, so refuse before adapter lookup or execution.
            raise RuntimeError(
                "Federated ingestion is disabled while canonical evidence intake is enabled; "
                "use the governed canonical evidence workflow."
            )

        adapter = self.adapters.get(source_type)
        if not adapter:
            raise ValueError(f"Unknown source type: {source_type}")

        # 1. Fetch
        raw_items = adapter.fetch(source_ref, **kwargs)
        if not raw_items:
            return {"status": "skipped", "reason": "no raw items fetched"}

        # 2. Parse & chunk (enforcing X40 rights stamping and chunker_version)
        chunker_version = kwargs.get("chunker_version", "v2.4-adaptive")
        chunks = adapter.parse_and_chunk(raw_items, chunker_version=chunker_version)

        # Rights gate: a real check that raises (an assert is stripped under python -O).
        # Runs before any write so a bad chunk cannot leave a partial dual-write.
        # X40: an unmapped source is stamped ``unverified`` and may be written (retrieval
        # excludes it); only revoked/unlicensed/missing stamps are refused.
        assert_chunks_ingestible(chunks)

        # 3. Dual-write (NOT atomic: Qdrant is written first, then Memgraph; a Memgraph
        # failure leaves the Qdrant points in place. Known limit, see lessons.md.)
        written_qdrant = 0
        written_memgraph = 0

        # Qdrant write. A missing sink must fail loudly: previously it fell through to
        # status "success" with written_qdrant=0, i.e. nothing indexed but reported done.
        if not (self.qdrant_service and hasattr(self.qdrant_service, "upsert_chunks")):
            raise RuntimeError("Federated ingestion has no Qdrant sink configured")
        # Why: the real signature is upsert_chunks(texts, vectors, metadatas, ...).
        # Passing the chunk dicts raised TypeError against the real service while
        # loose test stubs hid it; no embedder is a config error, so fail loudly.
        if self.embedder is None:
            raise RuntimeError("Federated ingestion has no embedder configured")
        try:
            texts = [c["content"] for c in chunks]
            vectors = self.embedder.encode(texts)
            written_qdrant = self.qdrant_service.upsert_chunks(
                texts, vectors, [c["metadata"] for c in chunks]
            )
        except Exception as e:
            logger.error("Qdrant dual-write failed: %s", e)
            raise RuntimeError(f"Atomic dual-write Qdrant failed: {e}")

        # Memgraph write (Zero Neo4j!)
        if self.memgraph_driver:
            try:
                with self.memgraph_driver.session() as session:
                    for c in chunks:
                        meta = c["metadata"]
                        session.run(
                            "CREATE (s:Source {type: $type, ref: $ref, rights: $rights, version: $version})",
                            type=meta.get("source_type"),
                            ref=str(meta.get("source_ref", source_ref)),
                            rights=meta.get("domain_rights_status"),
                            version=meta.get("chunker_version"),
                        )
                        written_memgraph += 1
            except Exception as e:
                logger.error("Memgraph dual-write failed: %s", e)
                raise RuntimeError(f"Atomic dual-write Memgraph failed: {e}")

        # A short write (store accepted fewer points than chunks) is partial, not success.
        short_write = isinstance(written_qdrant, int) and written_qdrant < len(chunks)
        return {
            "status": "partial" if short_write else "success",
            "source_type": source_type,
            "chunks_ingested": len(chunks),
            "written_qdrant": written_qdrant,
            "written_memgraph": written_memgraph,
        }
