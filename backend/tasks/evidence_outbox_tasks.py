"""Drain durable canonical evidence projection deliveries on the worker."""

from __future__ import annotations

import logging

from celery_config import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="tasks.evidence_outbox_tasks.drain_evidence_outbox", soft_time_limit=240)
def drain_evidence_outbox() -> dict[str, int]:
    from app.config import settings

    collection = settings.canonical_evidence_collection
    memgraph_enabled = settings.canonical_evidence_memgraph_projection_enabled
    okf_enabled = settings.canonical_evidence_okf_projection_enabled
    if not collection and not memgraph_enabled and not okf_enabled:
        return {}

    from app.dependencies import get_container
    from app.telemetry_db import _get_client
    from services.evidence_governance import EvidenceGovernanceStore

    client = _get_client()
    if client is None:
        raise RuntimeError("Canonical evidence outbox is unavailable")
    container = get_container()
    outbox = EvidenceGovernanceStore(client)
    from services.embedding_service import get_embedding_service

    def embed(text: str) -> list[float]:
        return get_embedding_service().encode_single(text)

    targets = [
        target
        for target, enabled in (
            ("qdrant", bool(collection)),
            ("memgraph", memgraph_enabled),
            ("okf", okf_enabled),
        )
        if enabled
    ]
    counts: dict[str, int] = {}
    for target in targets:
        delivered = 0
        try:
            if target == "qdrant":
                from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection

                handler = GovernedQdrantProjection(
                    client,
                    container.qdrant_client,
                    collection,
                    embed,
                ).apply
            elif target == "memgraph":
                from services.evidence_adapters.memgraph_projection import (
                    GovernedMemgraphProjection,
                )

                projection = GovernedMemgraphProjection(client, container.memgraph_driver)
                projection.verify_target()
                handler = projection.apply
            else:
                from services.evidence_adapters.okf_projection import GovernedOKFProjection

                handler = GovernedOKFProjection(client, embed).apply
            while delivered < 8 and outbox.dispatch_one(target, handler, lease_seconds=120):
                delivered += 1
        except Exception as exc:
            logger.error("Evidence outbox %s delivery failed: %s", target, type(exc).__name__)
        counts[target] = delivered
    return counts
