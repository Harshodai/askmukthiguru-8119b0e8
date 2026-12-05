"""Served-chat Memgraph and local-provider failure drills.

The API and PostgreSQL/PostgREST, Qdrant, Redis and Memgraph are real disposable services.
Embeddings are deterministic test vectors, and the OpenAI-compatible provider is a local fixture.
Evidence IDs still come from the seeded registry/projection. This module refuses to run unless
the dedicated loopback runner created the disposable project. That runner disables only the
separate on-device intent encoder to prevent unrelated Hugging Face model downloads.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlparse

import pytest

BACKEND = os.environ.get("OUTAGE_PROVIDER_BACKEND_URL", "")
PROJECT = os.environ.get("OUTAGE_PROVIDER_PROJECT", "")
COMPOSE_FILES = [f for f in os.environ.get("OUTAGE_PROVIDER_COMPOSE_FILES", "").split(":") if f]
EVIDENCE_IDS = set(filter(None, os.environ.get("OUTAGE_PROVIDER_EVIDENCE_IDS", "").split(",")))
REQUEST_TIMEOUT_S = 90
RECOVERY_DEADLINE_S = 45
QUESTION = "What do the teachings say about stillness during daily meditation?"

if (
    urlparse(BACKEND).hostname not in ("127.0.0.1", "localhost")
    or not PROJECT.startswith("amg-outage-provider-")
    or not EVIDENCE_IDS
):
    pytest.skip(
        "requires the loopback-only run_served_chat_memgraph_provider_outages.sh harness",
        allow_module_level=True,
    )


def _compose(*args: str) -> None:
    cmd = ["docker", "compose", "--project-name", PROJECT, "--env-file", "/dev/null"]
    for compose_file in COMPOSE_FILES:
        cmd += ["-f", compose_file]
    subprocess.run([*cmd, *args], check=True, timeout=120)


_turn = 0


def _chat(mode: str) -> tuple[int, dict]:
    global _turn
    _turn += 1
    question = f"Turn {_turn} [fixture-{mode}]: {QUESTION}"
    body = json.dumps(
        {
            "messages": [{"role": "user", "content": question}],
            "user_message": question,
            "session_id": f"anon:outage-provider-{uuid.uuid4().hex[:12]}",
        }
    ).encode()
    req = urllib.request.Request(
        f"{BACKEND}/api/chat?wait=true",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _fixture_stats() -> dict:
    command = ["docker", "compose", "--project-name", PROJECT, "--env-file", "/dev/null"]
    for compose_file in COMPOSE_FILES:
        command += ["-f", compose_file]
    command += [
        "exec",
        "-T",
        "provider-fixture",
        "python",
        "-c",
        "import json, urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8765/__fixture/stats', timeout=2).read().decode())",
    ]
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=5)
    return json.loads(result.stdout.strip().splitlines()[-1])


def _provider_preflight() -> dict:
    """Prove the API container can resolve and use the exact local fixture endpoint."""
    script = r'''
import json
import urllib.request

base = "http://provider-fixture:8765"
with urllib.request.urlopen(base + "/__fixture/stats", timeout=3) as response:
    assert response.status == 200
request = urllib.request.Request(
    base + "/chat/completions",
    data=json.dumps({
        "model": "fixture",
        "messages": [{"role": "user", "content": "preflight"}],
    }).encode(),
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(request, timeout=3) as response:
    body = json.loads(response.read())
assert body["choices"][0]["message"]["content"] == "3", body
print(json.dumps(body))
'''
    command = ["docker", "compose", "--project-name", PROJECT, "--env-file", "/dev/null"]
    for compose_file in COMPOSE_FILES:
        command += ["-f", compose_file]
    command += ["exec", "-T", "seeker-api", "python", "-c", script]
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module", autouse=True)
def _verify_fixture_transport():
    _provider_preflight()


def _assert_fixture_called(mode: str, previous: int) -> None:
    deadline = time.monotonic() + 5
    latest = {}
    while time.monotonic() < deadline:
        latest = _fixture_stats()
        if latest.get(mode, 0) > previous:
            return
        time.sleep(0.1)
    pytest.fail(f"local provider fixture did not receive {mode} request: {latest}")


def _assert_system_unavailable(status: int, payload: dict) -> None:
    assert status == 200, payload
    assert payload.get("citations") == [], payload
    verification = payload.get("verification") or {}
    assert verification.get("abstain_cause") == "system_unavailable", payload
    assert verification.get("passed") is False, payload
    assert "Stillness in daily meditation begins" not in str(payload.get("response", ""))


def _assert_served_only_seeded_evidence(payload: dict) -> None:
    citations = payload.get("citations") or []
    assert citations, payload
    cited_ids = {str(citation.get("evidence_id", "")) for citation in citations}
    assert cited_ids <= EVIDENCE_IDS, f"unseeded or synthetic evidence escaped: {cited_ids}"
    assert (payload.get("verification") or {}).get("passed") is True, payload


def _wait_for_recovery() -> None:
    deadline = time.monotonic() + RECOVERY_DEADLINE_S
    latest: tuple[int, dict] = (0, {})
    while time.monotonic() < deadline:
        latest = _chat("healthy")
        if latest[0] == 200 and (latest[1].get("citations") or []):
            _assert_served_only_seeded_evidence(latest[1])
            return
        time.sleep(1)
    pytest.fail(f"served chat did not recover after Memgraph restart: {latest}")


def test_served_chat_uses_only_canonical_evidence_while_memgraph_is_down():
    baseline_status, baseline = _chat("healthy")
    assert baseline_status == 200, baseline
    _assert_served_only_seeded_evidence(baseline)
    before = _fixture_stats().get("healthy", 0)
    _compose("stop", "memgraph")
    try:
        status, payload = _chat("healthy")
        assert status == 200, payload
        _assert_served_only_seeded_evidence(payload)
        _assert_fixture_called("healthy", before)
    finally:
        _compose("start", "memgraph")
    _wait_for_recovery()


@pytest.mark.parametrize("mode", ["timeout", "refusal"])
def test_served_chat_provider_failure_is_never_a_verified_answer(mode: str):
    before = _fixture_stats().get(mode, 0)
    status, payload = _chat(mode)
    _assert_fixture_called(mode, before)
    _assert_system_unavailable(status, payload)
