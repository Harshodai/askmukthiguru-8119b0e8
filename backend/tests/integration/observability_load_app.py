"""Seeker-live disposable API plus the application's real tracing initializer (26.9.3/26.9.5).

Why a wrapper: seeker_live_app builds the served chat stack but never calls
init_observability, so a trace from it would prove nothing about production wiring.
Fails loudly if tracing does not come up rather than silently serving untraced.
"""

from __future__ import annotations

from app.observability import init_observability
from tests.integration.seeker_live_app import app

if not init_observability(app):
    raise RuntimeError("init_observability failed: set OTEL_ENABLED=true and OTLP endpoint")
