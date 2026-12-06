"""Celery workers get the same tracing setup as the API (26.9.3)."""

from __future__ import annotations

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app import observability


@pytest.fixture
def captured(monkeypatch):
    # Why: the global provider can be set once per process, so capture the provider the
    # helper tries to install instead of really setting it (same approach as
    # test_observability_coverage_20261204).
    installed: list[TracerProvider] = []
    monkeypatch.setattr(trace, "set_tracer_provider", installed.append)
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: object())
    monkeypatch.setattr(observability, "_collector_reachable", lambda *a, **k: True)
    monkeypatch.setattr(observability, "_WORKER_INITIALIZED", False)
    monkeypatch.setenv("OTEL_ENABLED", "true")
    return installed


def test_worker_init_installs_redacting_provider(captured):
    assert observability.init_worker_observability() is True
    (provider,) = captured
    procs = list(provider._active_span_processor._span_processors)
    kinds = [type(p) for p in procs]
    # redaction must run before export, same as the API
    assert kinds.index(observability.PrivacyRedactionSpanProcessor) < kinds.index(
        BatchSpanProcessor
    )
    provider.shutdown()


def test_worker_init_noop_when_disabled(captured, monkeypatch):
    monkeypatch.setenv("OTEL_ENABLED", "false")
    assert observability.init_worker_observability() is False
    assert captured == []


def test_worker_init_is_idempotent(captured):
    assert observability.init_worker_observability() is True
    assert observability.init_worker_observability() is True
    assert len(captured) == 1
    captured[0].shutdown()


def test_worker_reuses_provider_without_starting_an_unused_exporter(captured, monkeypatch):
    from opentelemetry.exporter.otlp.proto.grpc import trace_exporter

    provider = TracerProvider(shutdown_on_exit=False)
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)

    def unexpected_exporter(**_kwargs):
        pytest.fail("provider reuse must not start a second exporter")

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", unexpected_exporter)
    try:
        assert observability.init_worker_observability() is True
        assert captured == []
        assert isinstance(
            provider._active_span_processor._span_processors[0],
            observability.PrivacyRedactionSpanProcessor,
        )
    finally:
        provider.shutdown()


def test_worker_init_never_raises(monkeypatch):
    monkeypatch.setenv("OTEL_ENABLED", "true")
    monkeypatch.setattr(observability, "_WORKER_INITIALIZED", False)

    def boom():
        raise RuntimeError("collector config broken")

    monkeypatch.setattr(observability, "_install_tracer_provider", boom)
    assert observability.init_worker_observability() is False


def test_celery_config_connects_worker_process_init():
    from celery.signals import worker_process_init

    import celery_config  # noqa: F401

    # weak=False stores the function itself (not a weakref) in the receiver list
    assert any(
        ref[1] is observability.init_worker_observability for ref in worker_process_init.receivers
    )
