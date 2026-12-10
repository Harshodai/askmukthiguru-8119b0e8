"""A4: every federated adapter answers every lifecycle step (callable or explicit UNSUPPORTED).

Why not isinstance(runtime_checkable Protocol): that only checks attribute names exist,
not that each step maps to something real. These tests resolve and inspect each entry.
"""

from __future__ import annotations

import pytest

from ingest.connector_contract import (
    LIFECYCLE_STEPS,
    UNSUPPORTED,
    Unsupported,
    assert_connector_contract,
)
from ingest.federated_engine import FederatedDataSourceIngestionEngine, SourceAdapter

ADAPTERS = sorted(FederatedDataSourceIngestionEngine().adapters.items())


def test_lifecycle_has_the_twelve_audited_steps():
    assert LIFECYCLE_STEPS == (
        "discover", "authorize", "identity", "acquire", "metadata_version", "hash",
        "normalize", "segment", "quality", "register", "project", "failure",
    )  # fmt: skip


@pytest.mark.parametrize("name,adapter", ADAPTERS)
def test_every_adapter_answers_every_step(name, adapter):
    contract = adapter.lifecycle_contract()
    assert tuple(contract) == LIFECYCLE_STEPS
    assert_connector_contract(adapter)
    for step, entry in contract.items():
        assert entry is not None, (name, step)
        if isinstance(entry, Unsupported):
            assert entry.reason.strip(), (name, step)
        else:
            assert callable(entry), (name, step)


@pytest.mark.parametrize("name,adapter", ADAPTERS)
def test_supported_steps_are_real_callables_of_the_adapter_or_module(name, adapter):
    import ingest.federated_engine as fe

    for step, entry in adapter.lifecycle_contract().items():
        if isinstance(entry, Unsupported):
            continue
        owned = getattr(entry, "__self__", None) is adapter
        module_fn = getattr(fe, getattr(entry, "__name__", ""), None) is entry
        assert owned or module_fn, (name, step, entry)
    # acquire/normalize are the adapter's own real methods, not stubs
    c = adapter.lifecycle_contract()
    assert c["acquire"] == adapter.fetch
    assert c["normalize"] == adapter.parse_and_chunk


def test_rights_identity_and_quality_gate_are_the_x40_functions():
    import ingest.federated_engine as fe

    c = ADAPTERS[0][1].lifecycle_contract()
    assert c["identity"] is fe._resolved_domain_rights
    assert c["quality"] is fe.assert_chunks_ingestible


def test_unsupported_steps_return_explicit_value_with_reason():
    c = dict(ADAPTERS)["youtube"].lifecycle_contract()
    for step in ("discover", "authorize", "hash", "register", "project"):
        assert isinstance(c[step], Unsupported)
        assert c[step].reason
    assert UNSUPPORTED("x") == Unsupported("x")
    with pytest.raises(ValueError):
        UNSUPPORTED("  ")


def test_quality_gate_rejects_revoked():
    from ingest.federated_engine import assert_chunks_ingestible

    assert_chunks_ingestible([{"metadata": {"domain_rights_status": "unverified"}}])
    with pytest.raises(ValueError, match="X40"):
        assert_chunks_ingestible([{"metadata": {"domain_rights_status": "revoked"}}])


class _Missing(SourceAdapter):
    def fetch(self, source_ref, **kwargs):
        return []

    def parse_and_chunk(self, raw_items, **kwargs):
        return []

    def lifecycle_contract(self):
        c = dict(super().lifecycle_contract())
        del c["hash"]
        return c


class _NoneStep(_Missing):
    def lifecycle_contract(self):
        c = dict(SourceAdapter.lifecycle_contract(self))
        c["hash"] = None
        return c


class _EmptyReason(_Missing):
    def lifecycle_contract(self):
        c = dict(SourceAdapter.lifecycle_contract(self))
        c["hash"] = Unsupported("")
        return c


@pytest.mark.parametrize("bad", [_Missing, _NoneStep, _EmptyReason])
def test_validator_rejects_incomplete_adapter(bad):
    with pytest.raises(ValueError):
        assert_connector_contract(bad())


def test_validator_rejects_object_without_contract():
    with pytest.raises(TypeError):
        assert_connector_contract(object())


def test_engine_enforces_contract_at_registration():
    # A broken adapter must fail engine construction, not just tests.
    class Broken(_Missing):
        pass

    eng = FederatedDataSourceIngestionEngine()
    with pytest.raises(ValueError):
        eng.register_adapter("broken", Broken())
    eng.register_adapter("ok", eng.adapters["youtube"].__class__())
    assert "ok" in eng.adapters
