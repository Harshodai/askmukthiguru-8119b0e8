"""Canary coverage and task-start re-attestation (audit d1c6997f8, P1/P2). No real sockets."""

from __future__ import annotations

import time

import pytest

from app.config import settings
from services import egress_attestation as ea


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    ea.clear_cache()
    monkeypatch.setattr(settings, "redis_url", "redis://redis:6379/0")
    monkeypatch.setattr(settings, "supabase_url", "http://supabase:54321")
    monkeypatch.setattr(settings, "qdrant_url", "http://qdrant:6333")
    monkeypatch.setattr(settings, "memgraph_uri", "bolt://memgraph:7687")
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    monkeypatch.setattr(ea, "_probe_udp_dns_unreachable", lambda *a, **k: True)
    yield
    ea.clear_cache()


def _tcp(monkeypatch, reachable: set[tuple[str, int]], seen: list | None = None):
    def fake(host, port, timeout_s, *, ipv6=False):
        if seen is not None:
            seen.append((host, port))
        return (host, port) not in reachable

    monkeypatch.setattr(ea, "_probe_tcp_unreachable", fake)


def test_all_blocked_passes_and_probes_every_canary(monkeypatch):
    seen: list = []
    _tcp(monkeypatch, set(), seen)
    assert ea.probe_direct_egress_blocked() == (True, "isolated")
    assert {
        ("1.1.1.1", 443),
        ("1.1.1.1", 8443),
        ("9.9.9.9", 443),
        ("169.254.169.254", 80),
        ("fd00:ec2::254", 80),
    } <= set(seen)


def test_internal_stores_are_not_canaries(monkeypatch):
    # Opus review P1: the isolated ingest worker must reach its own stores (compose `core`
    # network) to write what it ingests; probing them would refuse every task.
    seen: list = []
    _tcp(monkeypatch, {("qdrant", 6333), ("memgraph", 7687), ("supabase", 54321)}, seen)
    assert ea.probe_direct_egress_blocked() == (True, "isolated")
    assert not {("qdrant", 6333), ("memgraph", 7687), ("supabase", 54321)} & set(seen)


@pytest.mark.parametrize(
    "target,reason",
    [
        (("1.1.1.1", 8443), "direct_tcp_highport_allowed"),
        (("9.9.9.9", 443), "direct_tcp_second_ip_allowed"),
        (("169.254.169.254", 80), "metadata_ipv4_reachable"),
    ],
)
def test_one_reachable_target_fails_attestation(monkeypatch, target, reason):
    _tcp(monkeypatch, {target})
    assert ea.probe_direct_egress_blocked() == (False, reason)


def test_total_time_bounded_when_probe_hangs(monkeypatch):
    def hang(host, port, timeout_s, *, ipv6=False):
        time.sleep(3)
        return True

    monkeypatch.setattr(ea, "_probe_tcp_unreachable", hang)
    t0 = time.monotonic()
    ok, reason = ea.probe_direct_egress_blocked(timeout_s=0.2)
    assert not ok and reason.endswith(":probe_hung")
    assert time.monotonic() - t0 < 1.6  # timeout_s + 1s grace, plus slack


def test_failed_probe_drops_previous_positive_cache(monkeypatch):
    monkeypatch.setattr(settings, "egress_role", "ingest")
    monkeypatch.setattr(settings, "egress_gateway_url", "http://gw:8080")
    monkeypatch.setattr(
        ea, "probe_gateway_health", lambda *a, **k: (True, ea.expected_policy_version(), "ok")
    )
    monkeypatch.setattr(ea, "probe_direct_egress_blocked", lambda **k: (True, "isolated"))
    assert ea.check().ok
    monkeypatch.setattr(
        ea, "probe_direct_egress_blocked", lambda **k: (False, "direct_tcp_allowed")
    )
    assert not ea.check(force=True).ok
    assert not ea.check().ok  # no stale positive survives the failure


def test_task_start_reattests_and_refuses_when_network_changed(monkeypatch):
    from tasks import ingest_tasks

    monkeypatch.setattr(settings, "egress_role", "ingest")
    monkeypatch.setattr(settings, "egress_gateway_url", "http://gw:8080")
    monkeypatch.setattr(
        ea, "probe_gateway_health", lambda *a, **k: (True, ea.expected_policy_version(), "ok")
    )
    monkeypatch.setattr(ea, "probe_direct_egress_blocked", lambda **k: (True, "isolated"))
    assert ingest_tasks._youtube_ingestion_refusal(None) is None  # attested, cached

    monkeypatch.setattr(
        ea, "probe_direct_egress_blocked", lambda **k: (False, "direct_tcp_allowed")
    )
    refusal = ingest_tasks._youtube_ingestion_refusal(None)  # inside the TTL: must still re-probe
    assert refusal is not None and refusal["classification"] == "source_egress_unavailable"
