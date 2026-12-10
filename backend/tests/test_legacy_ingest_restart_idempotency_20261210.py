# ruff: noqa: F811  (pytest fixture re-imported from the DLQ test module)
"""Spec 26 cross-system gap: a crash mid-playlist must not cause duplicate ingestion on re-run.

Same real/fixture split as test_legacy_ingest_dlq_20261210.py (reused harness): real
`_ingest_playlist`, file-backed IngestionCheckpoint re-opened fresh after the "crash", real
FailedSourceLedger and `replay_pending`; Qdrant/embedder/LLM/transcript fetch are fakes.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from tests.test_legacy_ingest_dlq_20261210 import (  # noqa: F401  (fixture re-export)
    PL,
    _ledger,
    _load_replay,
    _patch,
    _videos,
    pipeline,
)


class _Crash(BaseException):
    """Process death mid-member: bypasses the per-member `except Exception` handler."""


def _indexed_urls(pipeline) -> list[str]:
    return [c.args[0].source_url for c in pipeline._embed_and_index.call_args_list]


@pytest.mark.asyncio
async def test_rerun_after_crash_skips_checkpointed_members_and_replays_failures_once(
    pipeline, monkeypatch
):
    a, b, c, d = _videos("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd")
    vids = [a, b, c, d]
    texts = {a["url"]: "text a", b["url"]: "", c["url"]: "text c", d["url"]: "text d"}

    async def fetch(videos, on_progress=None):
        return [
            {"text": texts[v["url"]], "error": "no captions"}
            if not texts[v["url"]]
            else {"text": texts[v["url"]]}
            for v in videos
        ]

    _patch(monkeypatch, vids, fetch)

    # Run 1: a indexed + checkpointed, b fails (ledger), process dies while indexing c.
    real_embed = pipeline._embed_and_index

    def embed_then_die(cfg):
        if cfg.source_url == c["url"]:
            raise _Crash
        return real_embed(cfg)

    pipeline._embed_and_index = embed_then_die
    with pytest.raises(_Crash):
        await pipeline._ingest_playlist(PL)
    # A1: b failed before the crash, so its ledger row is already durable (written as soon as
    # the next member starts), not lost with the in-memory error list.
    assert [r["source_identity"] for r in _ledger(pipeline).pending()] == ["bbbbbbbbbbb"]

    # Run 2 (fresh process, same backing file): a must NOT be re-indexed; c and d are.
    pipeline._embed_and_index = real_embed
    real_embed.reset_mock()
    res = await pipeline._ingest_playlist(PL)
    assert a["url"] not in _indexed_urls(pipeline)
    assert sorted(_indexed_urls(pipeline)) == sorted([c["url"], d["url"]])
    assert res["status"] == "partial" and res["videos_failed"] == 1

    # Ledger now holds exactly b, once; replay ingests it exactly once across two invocations.
    assert [r["source_identity"] for r in _ledger(pipeline).pending()] == ["bbbbbbbbbbb"]
    replay = _load_replay()
    ingest = AsyncMock(return_value={"status": "success"})
    first = await replay.replay_pending(_ledger(pipeline), ingest)
    second = await replay.replay_pending(_ledger(pipeline), ingest)
    assert (first, second) == ({"replayed": 1, "failed": 0}, {"replayed": 0, "failed": 0})
    ingest.assert_awaited_once_with(b["url"])

    # Run 3: everything checkpointed except nothing new is indexed again.
    real_embed.reset_mock()
    texts[b["url"]] = "text b"
    await pipeline._ingest_playlist(PL)
    assert _indexed_urls(pipeline) == [b["url"]]  # b only; a, c, d are skipped
