"""Recurring work that must enter the governed ingestion queue."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import settings

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()

# Cross-replica dedup: one Redis key per ISO week; TTL (8 days) outlives the slot so a late replica
# still sees the claim.
_YOUTUBE_SYNC_CLAIM_PREFIX = "scheduler:youtube-sync:slot:"
_YOUTUBE_SYNC_CLAIM_TTL_SECONDS = 8 * 24 * 60 * 60
# Atomic compare-and-set: only the process that holds the claim may overwrite its marker,
# so a late or duplicate process cannot clobber another replica's dispatch state.
_COMPARE_AND_SET_VALUE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
return 0
"""


def _configured_playlist_url() -> str:
    """Accept an explicit YouTube playlist only; never fall back to a channel page."""
    raw = (getattr(settings, "scheduled_youtube_sync_playlist_url", "") or "").strip()
    parsed = urlsplit(raw)
    query = parse_qs(parsed.query, keep_blank_values=True)
    playlist_ids = query.get("list", [])
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"youtube.com", "www.youtube.com"}
        or parsed.path != "/playlist"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or len(playlist_ids) != 1
        or not playlist_ids[0].strip()
    ):
        raise RuntimeError(
            "Scheduled YouTube sync requires an explicit https://www.youtube.com/playlist?list=... URL"
        )
    return f"https://www.youtube.com/playlist?list={playlist_ids[0].strip()}"


# Redis is mandatory here (fail closed): without it two replicas could each queue the weekly
# ingestion, so the job refuses to run rather than risk a duplicate.
def _get_scheduler_redis():
    redis_url = (getattr(settings, "redis_url", "") or "").strip()
    if not redis_url:
        raise RuntimeError("Scheduled YouTube sync requires Redis for cross-process deduplication")
    from redis import Redis

    client = Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_timeout=2,
        socket_connect_timeout=2,
    )
    return client


def _schedule_slot(now: datetime | None = None) -> str:
    """Return the UTC ISO week key shared by every process in this weekly slot."""
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    iso = instant.astimezone(UTC).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


async def sync_youtube_playlist() -> None:
    """Queue one tenant-scoped, governed playlist ingestion for this ISO week."""
    if not settings.enable_scheduled_youtube_sync:
        logger.info("Weekly YouTube playlist auto-sync is disabled by configuration")
        return

    tenant_id = (getattr(settings, "scheduled_youtube_sync_tenant_id", "") or "").strip()
    if not tenant_id:
        raise RuntimeError("Scheduled YouTube sync requires SCHEDULED_YOUTUBE_SYNC_TENANT_ID")
    if not settings.canonical_evidence_timed_caption_intake_enabled:
        raise RuntimeError(
            "Scheduled YouTube sync requires canonical timed-caption intake to remain enabled"
        )
    # Fail closed on config: the tenant, the timed-caption (canonical evidence) intake and an explicit
    # playlist are all required, so scheduled intake can never fall back to a legacy or channel-wide crawl.
    playlist_url = _configured_playlist_url()

    # Import before claiming the slot so an import/configuration failure does not
    # leave a false dispatch marker behind.
    from tasks.ingest_tasks import ingest_playlist

    slot = _schedule_slot()
    claim_key = f"{_YOUTUBE_SYNC_CLAIM_PREFIX}{slot}"
    claim_value = f"dispatching:{uuid4()}"
    redis_client = _get_scheduler_redis()
    try:
        await asyncio.to_thread(redis_client.ping)
        # A persistent slot marker gives at-most-once dispatch across API replicas.
        # It intentionally does not auto-clear on an ambiguous broker exception:
        # the broker may already have accepted the task. Operators must reconcile
        # the deterministic task id with Celery before clearing that slot marker.
        acquired = await asyncio.to_thread(
            redis_client.set,
            claim_key,
            claim_value,
            nx=True,
            ex=_YOUTUBE_SYNC_CLAIM_TTL_SECONDS,
        )
        if not acquired:
            logger.info("Weekly YouTube sync slot %s already claimed; skipping duplicate", slot)
            return

        # Deterministic task id so operators can reconcile this slot against Celery if dispatch is ambiguous.
        task_id = f"weekly-youtube-sync-{slot}"
        try:
            queued = await asyncio.to_thread(
                ingest_playlist.apply_async,
                args=(playlist_url, "en", ["general"], None, False),
                kwargs={"tenant_id": tenant_id, "require_governed": True},
                task_id=task_id,
            )
        except Exception:
            marker = f"dispatch-unknown:{task_id}"
            try:
                await asyncio.to_thread(
                    redis_client.eval,
                    _COMPARE_AND_SET_VALUE,
                    1,
                    claim_key,
                    claim_value,
                    marker,
                    _YOUTUBE_SYNC_CLAIM_TTL_SECONDS,
                )
            except Exception:
                logger.exception("Could not mark weekly sync dispatch outcome as unknown")
            logger.exception(
                "Weekly YouTube sync dispatch outcome is ambiguous for slot %s; "
                "the slot remains claimed pending Celery reconciliation",
                slot,
            )
            raise

        # Success path: replace our own 'dispatching' marker with the accepted task id (CAS, so it only
        # updates a claim this process still owns).
        marker = f"queued:{queued.id}"
        finalized = await asyncio.to_thread(
            redis_client.eval,
            _COMPARE_AND_SET_VALUE,
            1,
            claim_key,
            claim_value,
            marker,
            _YOUTUBE_SYNC_CLAIM_TTL_SECONDS,
        )
        if not finalized:
            logger.error(
                "Weekly YouTube task %s was accepted but its slot marker could not be finalized",
                queued.id,
            )
            return
        logger.info(
            "Weekly governed YouTube playlist queued: slot=%s task_id=%s",
            slot,
            queued.id,
        )
    finally:
        await asyncio.to_thread(redis_client.close)


def start_scheduler() -> None:
    """Start the APScheduler for recurring tasks."""
    scheduler.add_job(
        sync_youtube_playlist,
        CronTrigger(day_of_week="sun", hour=2, minute=0, timezone="UTC"),
        id="weekly_youtube_sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    scheduler.start()
    logger.info("APScheduler started (Weekly sync configured for Sunday 02:00 UTC)")


def shutdown_scheduler() -> None:
    """Gracefully shutdown the scheduler."""
    scheduler.shutdown()
    logger.info("APScheduler stopped")
