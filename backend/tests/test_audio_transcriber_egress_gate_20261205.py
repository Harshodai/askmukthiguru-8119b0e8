"""Remote audio downloads must stop before DNS or subprocess startup."""

from pathlib import Path
from unittest.mock import Mock

import pytest


def test_audio_download_fails_before_url_resolution_or_subprocess(monkeypatch, tmp_path):
    from ingest import audio_transcriber
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

    safety_check = Mock(side_effect=AssertionError("DNS/preflight must not run"))
    process_run = Mock(side_effect=AssertionError("yt-dlp must not start"))
    monkeypatch.setattr(audio_transcriber, "is_safe_public_url", safety_check)
    monkeypatch.setattr(audio_transcriber.subprocess, "run", process_run)
    monkeypatch.setattr(audio_transcriber.shutil, "which", Mock(return_value="/usr/bin/yt-dlp"))

    with pytest.raises(WebFetchEgressUnavailable):
        audio_transcriber.download_audio_stream(
            "https://www.youtube.com/watch?v=abcdefghijk", Path(tmp_path)
        )

    safety_check.assert_not_called()
    process_run.assert_not_called()
