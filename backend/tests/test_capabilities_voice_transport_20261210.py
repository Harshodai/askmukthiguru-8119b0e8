"""V15/FE-11: the capability manifest states the real voice transport (2026-12-10).

Why: voice is turn-based (browser speech recognition or MediaRecorder upload to
/api/speech/stt, then the answer is shown and can be read aloud). `voice_input:
"available"` alone let clients market it as real-time; the manifest now says what
it is. Full duplex / streaming is an owner decision, not shipped.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.api.capabilities import build_capability_manifest


def test_manifest_declares_turn_based_voice() -> None:
    manifest = build_capability_manifest(SimpleNamespace())
    assert manifest["voice"] == {
        "transport": "turn_based",
        "streaming": False,
        "full_duplex": False,
    }
    assert manifest["features"]["voice_input"] == "available"
