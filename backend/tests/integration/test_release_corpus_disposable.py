"""Runs the release + rollback drill against a throwaway Qdrant (needs docker + local Qdrant + manifest)."""

from __future__ import annotations

import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
MANIFEST = HERE.parents[2] / "evals/results/release_corpus_2026-12-07/manifest.json"


def _local_qdrant_up() -> bool:
    try:
        urllib.request.urlopen("http://localhost:6333/readyz", timeout=2)  # noqa: S310
        return True
    except OSError:
        return False


@pytest.mark.skipif(
    not (shutil.which("docker") or Path.home().joinpath(".docker/bin/docker").exists())
    or not MANIFEST.exists()
    or not _local_qdrant_up(),
    reason="needs docker, the manifest and the local Qdrant",
)
def test_release_and_rollback_drill():
    # why: subprocess.run(timeout=) SIGKILLs bash, so its cleanup trap never runs and the throwaway
    # container leaks. Send SIGTERM first so the trap removes it.
    proc = subprocess.Popen(
        ["bash", str(HERE / "run_release_corpus_disposable.sh")],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out, err = proc.communicate(timeout=900)
    except subprocess.TimeoutExpired:
        proc.terminate()
        out, err = proc.communicate(timeout=60)
        pytest.fail("release drill timed out\n" + out + err)
    assert proc.returncode == 0, out + err
    assert "DRILL PASS" in out
