"""ED-12: the yt-dlp info dict's upload_date reaches the ingest result as ISO published_at (Tier 3)."""

from __future__ import annotations

import sys
import types

import pytest

import ingest.youtube_loader as yl


def _wire(monkeypatch, info: dict):
    """Tier 1/2 miss; Tier 3 runs against a fake yt-dlp that writes a subtitle file."""
    monkeypatch.setattr(yl, "_require_youtube_egress", lambda: "http://gw")
    monkeypatch.setattr(yl, "_fetch_watch_page_captions", lambda *a, **k: None)
    monkeypatch.setattr(yl, "_parse_subtitle_file", lambda path: "[00:00:01.000] hello")
    monkeypatch.setattr(yl.settings, "enable_transcript_council", False, raising=False)
    monkeypatch.delenv("WHISPER_ONLY", raising=False)
    monkeypatch.setattr(yl, "_get_cookies_opts", lambda: {})  # never touch keychain/cookies
    monkeypatch.setattr(yl, "_get_js_runtime_opts", lambda: {})

    import services.egress_gateway_client as egc

    monkeypatch.setattr(egc, "proxy_url", lambda *a, **k: "http://proxy")
    monkeypatch.setattr(egc, "verify_job_final_url", lambda *a, **k: None)

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            with open(f"{self.opts['outtmpl']}.en.vtt", "w") as f:
                f.write("x")
            return info

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))


def test_tier3_upload_date_becomes_iso_published_at(monkeypatch):
    _wire(monkeypatch, {"webpage_url": "https://y/x", "upload_date": "20230330"})
    out = yl.fetch_transcript_hybrid("FakeVid00001")
    assert out["method"] == "youtube_captions"
    assert out["published_at"] == "2023-03-30"


@pytest.mark.parametrize("info", [{"webpage_url": "https://y/x"}, {"upload_date": "garbage"}])
def test_tier3_missing_or_bad_date_stays_absent(monkeypatch, info):
    _wire(monkeypatch, info)
    assert yl.fetch_transcript_hybrid("FakeVid00002")["published_at"] is None
