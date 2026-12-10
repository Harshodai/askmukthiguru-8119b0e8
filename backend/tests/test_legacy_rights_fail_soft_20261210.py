"""A3: release-registry lookup stays fail-soft, but never silently and never as 'licensed'.

REAL: `_resolve_active_source_version` and `_rights_degradation_meta`. The registry is a stub
that raises. X40: missing rights is 'unverified', never 'licensed'; chunker_version is untouched.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

from ingest.pipeline import IngestionPipeline


def _pipe(registry):
    p = IngestionPipeline(MagicMock(), MagicMock(), MagicMock(), release_registry=registry)
    return p


def test_registry_failure_is_still_fail_soft_but_logged_structured(caplog):
    reg = MagicMock()
    reg.get_active_version.side_effect = RuntimeError("control store down")
    p = _pipe(reg)
    with caplog.at_level(logging.WARNING, logger="ingest.pipeline"):
        v = p._resolve_active_source_version("vid12345678", 3)
    assert v == 3  # not fail-closed
    rec = next(
        r for r in caplog.records if getattr(r, "event", "") == "source_release_lookup_failed"
    )
    assert rec.source_identity == "vid12345678" and rec.version_used == 3


def test_degraded_source_is_stamped_unverified_never_licensed():
    reg = MagicMock()
    reg.get_active_version.side_effect = RuntimeError("down")
    p = _pipe(reg)
    p._resolve_active_source_version("vid12345678", 1)
    meta = p._rights_degradation_meta("https://www.youtube.com/watch?v=vid12345678", None)
    assert meta["domain_rights_status"] == "unverified"
    assert meta["rights_status"] == "unverified"
    assert meta["source_release_lookup"] == "degraded_fallback"
    assert "chunker_version" not in meta  # never synthesize a chunker_version


def test_healthy_source_gets_no_rights_override():
    reg = MagicMock()
    reg.get_active_version.return_value = 2
    p = _pipe(reg)
    p._resolve_active_source_version("vid12345678", 1)
    assert p._rights_degradation_meta("https://www.youtube.com/watch?v=vid12345678", None) == {}
