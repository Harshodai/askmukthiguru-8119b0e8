"""Telemetry failures must remain visible and queued traces must be retryable."""

import asyncio
import json
from unittest.mock import MagicMock

import pytest

import app.telemetry_db as telemetry_db
from app.telemetry_db import TelemetryBackendError
from app.telemetry_sink import SupabaseTelemetrySink, TelemetryWorker


def test_recent_traces_raises_when_database_client_is_missing(monkeypatch):
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: None)

    with pytest.raises(TelemetryBackendError, match="storage unavailable"):
        asyncio.run(telemetry_db.get_recent_traces())


def test_recent_traces_raises_when_database_query_fails(monkeypatch):
    query = MagicMock()
    query.select.return_value = query
    query.order.return_value = query
    query.limit.return_value = query
    query.execute.side_effect = RuntimeError("database offline")
    client = MagicMock()
    client.table.return_value = query
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: client)

    with pytest.raises(TelemetryBackendError, match="storage unavailable"):
        asyncio.run(telemetry_db.get_recent_traces())


def test_query_trace_raises_when_database_client_is_missing(monkeypatch):
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: None)
    with pytest.raises(TelemetryBackendError, match="storage unavailable"):
        asyncio.run(telemetry_db.get_query_trace("trace-1"))


def test_direct_sink_returns_false_when_primary_trace_write_fails():
    sink = SupabaseTelemetrySink.__new__(SupabaseTelemetrySink)
    sink.client = MagicMock()
    sink._consecutive_write_failures = 0
    sink.client.table.return_value.upsert.return_value.execute.side_effect = RuntimeError(
        "database offline"
    )

    result = asyncio.run(
        sink.log_query_trace_direct(
            {
                "query_id": "53b8d655-3223-4730-b6d1-7d8130464001",
                "created_at": "2026-11-29T00:00:00+00:00",
                "query_text": "test question",
            }
        )
    )

    assert result is False
    assert sink._consecutive_write_failures == 1


def test_worker_does_not_advance_or_trim_after_failed_trace_write():
    async def run():
        attempted = asyncio.Event()

        class FakeRedis:
            sets = []
            trims = 0

            async def get(self, _key):
                return b"0-0"

            async def xread(self, streams, count=None, block=None):
                assert streams == {"telemetry:stream": "0-0"}
                return [
                    (
                        b"telemetry:stream",
                        [
                            (b"1-0", {b"payload": json.dumps({"query_id": "trace-1"}).encode()}),
                            (b"2-0", {b"payload": json.dumps({"query_id": "trace-2"}).encode()}),
                        ],
                    )
                ]

            async def set(self, _key, value):
                self.sets.append(value)

            async def xtrim(self, *_args, **_kwargs):
                self.trims += 1

        redis = FakeRedis()

        class FailingSink:
            client = object()
            writes = 0

            async def log_query_trace_direct(self, _payload):
                self.writes += 1
                if self.writes == 1:
                    return True
                attempted.set()
                return False

        sink = FailingSink()
        sink.redis = redis
        worker = TelemetryWorker(sink)
        worker.running = True
        task = asyncio.create_task(worker._loop())
        await asyncio.wait_for(attempted.wait(), timeout=2)
        task.cancel()
        await task

        assert redis.sets == ["1-0"]
        assert redis.trims == 0

    asyncio.run(run())


def test_worker_advances_and_trims_after_successful_trace_write():
    async def run():
        attempted = asyncio.Event()
        trimmed = asyncio.Event()

        class FakeRedis:
            stored_cursor = b"0-0"
            sets = []
            trims = 0

            async def get(self, _key):
                return self.stored_cursor

            async def xread(self, streams, count=None, block=None):
                if streams["telemetry:stream"] == "0-0":
                    return [
                        (
                            b"telemetry:stream",
                            [(b"1-0", {b"payload": json.dumps({"query_id": "trace-1"}).encode()})],
                        )
                    ]
                await asyncio.sleep(0.2)
                return []

            async def set(self, _key, value):
                self.stored_cursor = value.encode() if isinstance(value, str) else value
                self.sets.append(value)

            async def xtrim(self, *_args, **_kwargs):
                self.trims += 1
                trimmed.set()

        redis = FakeRedis()

        class SuccessfulSink:
            client = object()

            async def log_query_trace_direct(self, _payload):
                attempted.set()
                return True

        sink = SuccessfulSink()
        sink.redis = redis
        worker = TelemetryWorker(sink)
        worker.running = True
        task = asyncio.create_task(worker._loop())
        await asyncio.wait_for(attempted.wait(), timeout=2)
        await asyncio.wait_for(trimmed.wait(), timeout=2)
        task.cancel()
        await task

        assert redis.stored_cursor == b"1-0"
        assert redis.sets == ["1-0"]
        assert redis.trims == 1

    asyncio.run(run())


def test_worker_keeps_item_pending_when_direct_write_raises_runtime_error():
    async def run():
        attempted = asyncio.Event()

        class FakeRedis:
            sets = []
            trims = 0

            async def get(self, _key):
                return b"0-0"

            async def xread(self, streams, count=None, block=None):
                assert streams == {"telemetry:stream": "0-0"}
                return [
                    (
                        b"telemetry:stream",
                        [(b"1-0", {b"payload": json.dumps({"query_id": "trace-1"}).encode()})],
                    )
                ]

            async def set(self, _key, value):
                self.sets.append(value)

            async def xtrim(self, *_args, **_kwargs):
                self.trims += 1

        redis = FakeRedis()

        class RaisingSink:
            client = object()

            async def log_query_trace_direct(self, _payload):
                attempted.set()
                raise RuntimeError("boom during sanitize")

        sink = RaisingSink()
        sink.redis = redis
        worker = TelemetryWorker(sink)
        worker.running = True
        task = asyncio.create_task(worker._loop())
        await asyncio.wait_for(attempted.wait(), timeout=2)
        task.cancel()
        await task

        assert redis.sets == []
        assert redis.trims == 0

    asyncio.run(run())
