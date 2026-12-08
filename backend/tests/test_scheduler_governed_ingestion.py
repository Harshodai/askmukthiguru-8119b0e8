"""Weekly YouTube sync must dispatch only governed, tenant-scoped work."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.closed = False

    def ping(self) -> bool:
        return True

    def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool:
        assert nx is True
        assert ex == 8 * 24 * 60 * 60
        if key in self.values:
            return False
        self.values[key] = value
        return True

    def eval(
        self, _script: str, _key_count: int, key: str, expected: str, value: str, ttl: int
    ) -> int:
        assert ttl == 8 * 24 * 60 * 60
        if self.values.get(key) != expected:
            return 0
        self.values[key] = value
        return 1

    def close(self) -> None:
        self.closed = True


def _enable_governed_schedule(monkeypatch, *, url=None, tenant="schedule-tenant"):
    from infrastructure import scheduler

    monkeypatch.setattr(scheduler.settings, "enable_scheduled_youtube_sync", True)
    monkeypatch.setattr(scheduler.settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.setattr(
        scheduler.settings,
        "scheduled_youtube_sync_playlist_url",
        ("https://www.youtube.com/playlist?list=PLApprovedFixture" if url is None else url),
    )
    monkeypatch.setattr(scheduler.settings, "scheduled_youtube_sync_tenant_id", tenant)
    return scheduler


@pytest.mark.asyncio
async def test_weekly_sync_queues_only_configured_governed_playlist_and_tenant(monkeypatch):
    scheduler = _enable_governed_schedule(
        monkeypatch,
        url="https://www.youtube.com/playlist?list=PLApprovedFixture&index=2",
    )
    redis = FakeRedis()
    monkeypatch.setattr(scheduler, "_get_scheduler_redis", lambda: redis)
    task = Mock()
    task.apply_async.return_value = SimpleNamespace(id="weekly-youtube-sync-2026-W49")
    monkeypatch.setattr("tasks.ingest_tasks.ingest_playlist", task)
    monkeypatch.setattr(scheduler, "_schedule_slot", lambda: "2026-W49")

    await scheduler.sync_youtube_playlist()

    task.apply_async.assert_called_once_with(
        args=(
            "https://www.youtube.com/playlist?list=PLApprovedFixture",
            "en",
            ["general"],
            None,
            False,
        ),
        kwargs={"tenant_id": "schedule-tenant", "require_governed": True},
        task_id="weekly-youtube-sync-2026-W49",
    )
    assert redis.values["scheduler:youtube-sync:slot:2026-W49"] == (
        "queued:weekly-youtube-sync-2026-W49"
    )
    assert redis.closed

    await scheduler.sync_youtube_playlist()
    task.apply_async.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "tenant", "caption_intake_enabled", "message"),
    [
        (None, "", True, "SCHEDULED_YOUTUBE_SYNC_TENANT_ID"),
        ("", "tenant-a", True, "explicit https://www.youtube.com/playlist"),
        (
            "https://www.youtube.com/@channel/videos",
            "tenant-a",
            True,
            "explicit https://www.youtube.com/playlist",
        ),
        (None, "tenant-a", False, "canonical timed-caption intake"),
    ],
)
async def test_weekly_sync_fails_closed_without_governed_configuration(
    monkeypatch, url, tenant, caption_intake_enabled, message
):
    scheduler = _enable_governed_schedule(monkeypatch, url=url, tenant=tenant)
    monkeypatch.setattr(
        scheduler.settings,
        "canonical_evidence_timed_caption_intake_enabled",
        caption_intake_enabled,
    )
    get_redis = Mock(side_effect=AssertionError("must validate before claiming the slot"))
    monkeypatch.setattr(scheduler, "_get_scheduler_redis", get_redis)
    task = Mock()
    monkeypatch.setattr("tasks.ingest_tasks.ingest_playlist", task)

    with pytest.raises(RuntimeError, match=message):
        await scheduler.sync_youtube_playlist()

    get_redis.assert_not_called()
    task.apply_async.assert_not_called()


@pytest.mark.asyncio
async def test_weekly_sync_fails_closed_when_redis_unavailable(monkeypatch):
    scheduler = _enable_governed_schedule(monkeypatch)
    get_redis = Mock(side_effect=RuntimeError("Redis unavailable"))
    monkeypatch.setattr(scheduler, "_get_scheduler_redis", get_redis)
    task = Mock()
    monkeypatch.setattr("tasks.ingest_tasks.ingest_playlist", task)

    with pytest.raises(RuntimeError, match="Redis unavailable"):
        await scheduler.sync_youtube_playlist()

    task.apply_async.assert_not_called()


@pytest.mark.asyncio
async def test_ambiguous_broker_exception_retains_slot_claim_and_suppresses_replay(monkeypatch):
    scheduler = _enable_governed_schedule(monkeypatch)
    redis = FakeRedis()
    monkeypatch.setattr(scheduler, "_get_scheduler_redis", lambda: redis)
    monkeypatch.setattr(scheduler, "_schedule_slot", lambda: "2026-W49")
    task = Mock()
    task.apply_async.side_effect = TimeoutError("broker response was lost")
    monkeypatch.setattr("tasks.ingest_tasks.ingest_playlist", task)

    with pytest.raises(TimeoutError, match="broker response was lost"):
        await scheduler.sync_youtube_playlist()

    claim_key = "scheduler:youtube-sync:slot:2026-W49"
    assert redis.values[claim_key] == "dispatch-unknown:weekly-youtube-sync-2026-W49"
    assert redis.closed

    task.apply_async.side_effect = None
    await scheduler.sync_youtube_playlist()
    task.apply_async.assert_called_once()


def test_schedule_slot_uses_utc_iso_week_not_local_timezone():
    from infrastructure.scheduler import _schedule_slot

    assert _schedule_slot(datetime(2026, 12, 6, 2, tzinfo=UTC)) == "2026-W49"
