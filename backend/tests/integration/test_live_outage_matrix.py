"""Live outage matrix against the REAL /api/chat route (driven by run_live_outage_matrix.sh).

REAL vs FIXTURE: the HTTP route, pipeline, ONNX embeddings and the Redis/Qdrant/PostgREST
containers are real; each outage is a real `docker compose stop`. Only the data is synthetic.
This module refuses to run unless it is pointed at a loopback API AND a throwaway compose
project created by the runner, so it can never stop a developer's or production stack.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from http.client import RemoteDisconnected
from urllib.parse import urlparse

import pytest

BACKEND = os.environ.get("OUTAGE_MATRIX_BACKEND_URL", "")
PROJECT = os.environ.get("OUTAGE_MATRIX_PROJECT", "")
COMPOSE_FILES = [f for f in os.environ.get("OUTAGE_MATRIX_COMPOSE_FILES", "").split(":") if f]
REQUEST_TIMEOUT_S = 90  # bounded: a hung dependency must fail the test, not the run
RECOVERY_DEADLINE_S = 60
QUESTION = "What do the teachings say about stillness during daily meditation?"

# Why a hard refusal here and not only in the shell script: pytest can be invoked directly.
_host = urlparse(BACKEND).hostname
if _host not in ("127.0.0.1", "localhost") or not PROJECT.startswith("amg-outage-matrix-"):
    pytest.skip(
        "refusing: needs loopback OUTAGE_MATRIX_BACKEND_URL and an amg-outage-matrix-* "
        "compose project (use run_live_outage_matrix.sh)",
        allow_module_level=True,
    )


def _compose(*args: str) -> None:
    cmd = ["docker", "compose", "--project-name", PROJECT, "--env-file", "/dev/null"]
    for f in COMPOSE_FILES:
        cmd += ["-f", f]
    subprocess.run([*cmd, *args], check=True, timeout=180)


_turn = 0


def _chat() -> tuple[int, dict]:
    """One anonymous turn. A unique question per call so the in-memory exact cache cannot
    answer for a dead dependency and hide the outage."""
    global _turn
    _turn += 1
    # Why a prefix, not a suffix: a trailing "(turn N)" defeats the "ends with ?" interrogative
    # check in is_meditation_imperative, so the bridge hands the turn to the meditation graph
    # and no clip is ever served (a fixture artifact, not an outage).
    question = f"Turn {_turn}: {QUESTION}"
    body = json.dumps(
        {
            "messages": [{"role": "user", "content": question}],
            "user_message": question,
            "session_id": f"anon:outage-{uuid.uuid4().hex[:12]}",
        }
    ).encode()
    req = urllib.request.Request(
        f"{BACKEND}/api/chat?wait=true",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _assert_serving(payload: dict) -> None:
    assert payload.get("citations"), f"expected a served clip, got: {payload.get('response')!r}"
    assert (payload.get("verification") or {}).get("abstain_cause") is None


def _assert_system_unavailable(status: int, payload: dict) -> None:
    # Honest abstain: still HTTP 200, no clip, and the cause says the CHECK failed (not "no
    # teaching exists"). verification.passed is False only for this cause.
    assert status == 200, payload
    assert payload["citations"] == []
    ver = payload["verification"]
    assert ver["abstain_cause"] == "system_unavailable"
    assert ver["passed"] is False


def _assert_recovers() -> None:
    deadline = time.monotonic() + RECOVERY_DEADLINE_S
    last: tuple[int, dict] = (0, {})
    while time.monotonic() < deadline:
        last = _chat()
        if last[0] == 200 and last[1].get("citations"):
            return
        time.sleep(3)
    pytest.fail(f"did not recover within {RECOVERY_DEADLINE_S}s: {last}")


def test_baseline_serves_before_any_outage():
    status, payload = _chat()
    assert status == 200, payload
    _assert_serving(payload)


def test_redis_down_degrades_but_keeps_serving_then_recovers():
    _compose("stop", "seeker-redis")
    try:
        status, payload = _chat()
        assert status == 200, payload  # quota/rate-limit/cache degrade to in-process, no 500
        _assert_serving(payload)
    finally:
        _compose("start", "seeker-redis")
    _assert_recovers()


def test_api_restart_recovers_governed_serving_without_reseeding():
    status, before = _chat()
    assert status == 200
    _assert_serving(before)

    # Restart only the serving process. The canonical registry and indexes must
    # remain usable without retaining the previous process's caches.
    _compose("restart", "seeker-api")
    deadline = time.monotonic() + REQUEST_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(BACKEND + "/health", timeout=2) as response:
                if response.status == 200:
                    break
        except (urllib.error.URLError, RemoteDisconnected, TimeoutError):
            pass
        time.sleep(1)
    else:
        pytest.fail("seeker API did not become healthy after restart")

    status, after = _chat()
    assert status == 200
    _assert_serving(after)


@pytest.mark.parametrize("service", ["qdrant", "editorial-integration-rest"])
def test_store_down_abstains_as_system_unavailable_then_recovers(service):
    _compose("stop", service)
    try:
        status, payload = _chat()
        _assert_system_unavailable(status, payload)
    finally:
        _compose("start", service)
    _assert_recovers()
