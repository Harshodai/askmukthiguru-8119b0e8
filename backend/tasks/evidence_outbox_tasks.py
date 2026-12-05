"""Drain durable canonical evidence projection deliveries on the worker."""

from __future__ import annotations

import logging

from app.workflow_telemetry import log_context, record_event, workflow_span
from celery_config import celery_app

logger = logging.getLogger(__name__)


def _dispatch_observed(outbox, target: str, handler, *, lease_seconds: int) -> bool:
    """dispatch_one with spans/counters for claim, project, ack, retry and fence rejection.

    Why here and not inside EvidenceGovernanceStore: the store stays a pure data port; the
    worker owns telemetry. The handler wrapper tells us the claim succeeded and whether the
    projection ran, which is what distinguishes a handler failure (retried) from a refused
    acknowledgment (lease expired or fenced), as both surface as exceptions.
    """
    workflow = f"evidence_outbox.{target}"
    state = {"claimed": False, "projected": False}

    def observed_handler(delivery: dict) -> None:
        state["claimed"] = True
        record_event(workflow, "claimed")
        # delivery id is an int row id, not user text, so it is safe as an attribute.
        with workflow_span(
            f"{workflow}.project",
            workflow=workflow,
            delivery_id=delivery.get("id"),
            lease_seconds=lease_seconds,
        ):
            try:
                handler(delivery)
            except Exception:
                record_event(workflow, "retried")
                raise
        state["projected"] = True
        record_event(workflow, "projected")

    with workflow_span(f"{workflow}.dispatch", target=target):
        try:
            delivered = outbox.dispatch_one(target, observed_handler, lease_seconds=lease_seconds)
        except Exception:
            # Handler failures were already counted as "retried"; anything raised after a
            # successful projection is the ack being refused (lease expired / fence).
            if state["projected"]:
                record_event(workflow, "fence_rejected")
            elif not state["claimed"]:
                record_event(workflow, "claim_error")
            raise
    record_event(workflow, "acked" if delivered else "idle")
    return delivered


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
    # Why: a swallowed projection failure made the Celery task report SUCCESS, so Celery failure
    # metrics and alerts never saw a stuck outbox. Collect failures, let every other target run,
    # then fail the task once at the end (§26.3.8/§26.9.6).
    failed: dict[str, str] = {}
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
            while delivered < 8 and _dispatch_observed(outbox, target, handler, lease_seconds=120):
                delivered += 1
        except Exception as exc:
            # Exception TYPE only: messages can echo row content. The lease was already
            # released by dispatch_one, so the delivery stays retryable on the next beat.
            failed[target] = type(exc).__name__
            logger.error(
                "Evidence outbox %s delivery failed: %s %s",
                target,
                type(exc).__name__,
                log_context(),
            )
        counts[target] = delivered
    if failed:
        for target in failed:
            record_event(f"evidence_outbox.{target}", "projection_failed")
        # Why raise: this is the only signal Celery's own failure state/metrics can see.
        raise RuntimeError(
            "Evidence outbox projection failed for "
            + ", ".join(f"{t} ({e})" for t, e in failed.items())
            + f"; delivered={counts}"
        )
    return counts
