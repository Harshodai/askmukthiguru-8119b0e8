"""The PDF inventory is scoped, read-only, and never treats absence as deletion authority."""

import hashlib
import os
from types import SimpleNamespace

import pytest

from ingest.pdf_reconciliation import inspect_pdf_object


class Registry:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []

    def table(self, name):
        assert name == "pdf_source_objects"
        return self

    def select(self, fields):
        return self

    def eq(self, name, value):
        self.filters.append((name, value))
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


def test_unregistered_object_is_only_an_observation_and_repeatable(tmp_path):
    data = b"%PDF-1.4 test bytes"
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    os.utime(path, (1, 1))
    registry = Registry([])
    for _ in range(2):
        assert (
            inspect_pdf_object(registry, str(tmp_path), "tenant-a", sha, min_age_s=60).status
            == "unconfirmed"
        )
        assert path.read_bytes() == data
    assert registry.filters[:2] == [("tenant_id", "tenant-a"), ("source_sha256", sha)]
    assert (
        inspect_pdf_object(Registry([{}]), str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "registered"
    )


def test_recent_and_malformed_objects_are_not_candidates(tmp_path):
    sha = hashlib.sha256(b"correct").hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"wrong")
    assert (
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "too_recent"
    )
    os.utime(path, (1, 1))
    assert (
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "invalid_object"
    )
    assert path.read_bytes() == b"wrong"


def test_registration_after_lookup_cannot_delete_object(tmp_path):
    data = b"%PDF-1.4 concurrent registration"
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    os.utime(path, (1, 1))
    registry = Registry([])
    assert (
        inspect_pdf_object(registry, str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "unconfirmed"
    )
    registry.rows = [{}]  # the earlier RPC can commit after the absent-row observation
    assert (
        inspect_pdf_object(registry, str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "registered"
    )
    assert path.read_bytes() == data


def test_symlinked_tenant_directory_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "tenant-a").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", "a" * 64, min_age_s=60)


@pytest.mark.parametrize("age", [0, -1, float("nan"), float("inf")])
def test_age_must_be_finite_and_positive(tmp_path, age):
    with pytest.raises(ValueError):
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", "a" * 64, min_age_s=age)


def test_registry_failure_is_not_reported_as_unconfirmed(tmp_path):
    data = b"%PDF-1.4 registry failure"
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    os.utime(path, (1, 1))

    class FailedRegistry(Registry):
        def execute(self):
            raise RuntimeError("registry unavailable")

    with pytest.raises(RuntimeError, match="registry unavailable"):
        inspect_pdf_object(FailedRegistry([]), str(tmp_path), "tenant-a", sha, min_age_s=60)
    assert path.read_bytes() == data


@pytest.mark.parametrize("tenant,sha", [("../outside", "a" * 64), ("a", "../bad")])
def test_invalid_scope_rejected(tmp_path, tenant, sha):
    with pytest.raises(ValueError):
        inspect_pdf_object(Registry([]), str(tmp_path), tenant, sha, min_age_s=1)


# --- fenced collector -------------------------------------------------------------------------
from datetime import UTC

from ingest.pdf_reconciliation import collect_orphans, recover_stale_claims  # noqa: E402


class FenceClient:
    """Stateful mock of the registry plus the durable claim RPCs (mirrors the v4 SQL semantics)."""

    def __init__(self, registered=(), register_at_claim=(), version=4):
        self.registered = set(registered)
        self.register_at_claim = set(register_at_claim)  # commits between scan and claim
        self.rows = {}  # sha -> {"state", "generation", "deleted_seq"}
        self.version = version
        self._seq = 0
        self.on_claim = None  # hook run right after a successful claim
        self.on_mark_deleted = None
        self.rpc_params = []
        self._table = None
        self._sha = None
        self._call = None

    def begin_upload(self):
        self._seq += 1
        return self._seq

    def register(self, sha, upload_lease=None):
        """What register_pdf_source does: refuse claimed keys or stale/missing upload leases."""
        if sha in self.registered:
            return
        if row := self.rows.get(sha):
            if (
                row["state"] not in ("deleted", "available")
                or upload_lease is None
                or upload_lease <= row["deleted_seq"]
            ):
                raise RuntimeError("fenced")
            row["state"] = "available"
        self.registered.add(sha)

    # query-builder surface
    def table(self, name):
        self._table, self._call = name, None
        return self

    def select(self, _):
        return self

    def limit(self, _):
        return self

    def eq(self, name, value):
        if name == "source_sha256":
            self._sha = value
        return self

    def rpc(self, name, params):
        self._call = (name, params)
        self.rpc_params.append((name, params))
        return self

    def execute(self):
        if self._call is None and self._table == "pdf_source_objects":
            return SimpleNamespace(data=[{}] if self._sha in self.registered else [])
        if self._call is None:
            return SimpleNamespace(
                data=[
                    {
                        "source_sha256": k,
                        "generation": v["generation"],
                        "claimed_at": v.get("claimed_at", "2000-01-01T00:00:00+00:00"),
                    }
                    for k, v in self.rows.items()
                    if v["state"] == "claimed"
                ]
            )
        name, p = self._call
        sha = p.get("p_source_sha256")
        if name == "pdf_orphan_fence_version":
            return SimpleNamespace(data=self.version)
        if name == "begin_pdf_upload":
            return SimpleNamespace(data=self.begin_upload())
        if name == "claim_pdf_orphan_deletion":
            if sha in self.registered or sha in self.register_at_claim:
                self.registered.add(sha)
                return SimpleNamespace(data="registered")
            row = self.rows.get(sha)
            self._seq += 1
            gen = row["generation"] + 1 if row else 1
            self.rows[sha] = {
                "state": "claimed",
                "generation": gen,
                "deleted_seq": self._seq,
            }
            if self.on_claim:
                self.on_claim(sha)
            return SimpleNamespace(data=f"claimed:{gen}")
        row = self.rows.get(sha)
        ok = bool(row and row["state"] == "claimed" and row["generation"] == p["p_generation"])
        if ok and name == "release_pdf_orphan_claim":
            self._seq += 1
            row["state"] = "available"
            row["deleted_seq"] = self._seq
        if ok and name == "mark_pdf_orphan_deleted":
            if self.on_mark_deleted:
                self.on_mark_deleted(sha)
            self._seq += 1
            row["state"] = "deleted"
            row["deleted_seq"] = self._seq
            row["actor"] = p["p_actor"]
        return SimpleNamespace(data=ok)


def _put(tmp_path, data, age=True):
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / "t" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if age:
        os.utime(path, (1, 1))
    return sha, path


def _apply(client, tmp_path, **kw):
    return collect_orphans(client, str(tmp_path), "t", apply=True, deletion_enabled=True, **kw)


def _recover(client, tmp_path, **kw):
    return recover_stale_claims(client, str(tmp_path), "t", apply=True, recovery_enabled=True, **kw)


def test_dry_run_deletes_nothing_and_never_claims(tmp_path):
    sha, path = _put(tmp_path, b"%PDF orphan")
    client = FenceClient()
    out = collect_orphans(client, str(tmp_path), "t")
    assert [(r.source_sha256, r.outcome) for r in out] == [(sha, "would_delete")]
    assert path.exists() and client.rpc_params == []


def test_hold_and_missing_fence_fail_closed(tmp_path):
    _, path = _put(tmp_path, b"%PDF held")
    with pytest.raises(RuntimeError, match="deletion disabled"):
        collect_orphans(FenceClient(), str(tmp_path), "t", apply=True)
    with pytest.raises(RuntimeError, match="recovery disabled"):
        recover_stale_claims(FenceClient(), str(tmp_path), "t", apply=True)
    for bad_version in (None, 3):
        with pytest.raises(RuntimeError, match="fence migration"):
            _apply(FenceClient(version=bad_version), tmp_path)
        with pytest.raises(RuntimeError, match="fence migration"):
            _recover(FenceClient(version=bad_version), tmp_path)
    assert path.exists()


def test_young_orphan_is_never_deleted(tmp_path):
    _, path = _put(tmp_path, b"%PDF young", age=False)
    out = _apply(FenceClient(), tmp_path)
    assert out[0].outcome == "skipped:too_recent" and path.exists()


def test_registered_object_is_never_deleted(tmp_path):
    sha, path = _put(tmp_path, b"%PDF registered")
    client = FenceClient(registered={sha})
    out = _apply(client, tmp_path)
    assert out[0].outcome == "skipped:registered" and path.exists() and client.rows == {}


def test_registration_between_scan_and_delete_is_not_deleted(tmp_path):
    sha, path = _put(tmp_path, b"%PDF raced")
    client = FenceClient(register_at_claim={sha})
    out = _apply(client, tmp_path)
    assert out[0].outcome == "skipped:registered" and path.exists() and client.rows == {}


def test_apply_deletes_only_eligible_and_leaves_terminal_tombstone(tmp_path):
    orphan, orphan_path = _put(tmp_path, b"%PDF orphan one")
    reg, reg_path = _put(tmp_path, b"%PDF kept")
    _, young_path = _put(tmp_path, b"%PDF young two", age=False)
    client = FenceClient(registered={reg})
    out = {r.source_sha256: r.outcome for r in _apply(client, tmp_path)}
    assert out[orphan] == "deleted" and not orphan_path.exists()
    assert reg_path.exists() and young_path.exists()
    assert client.rows[orphan]["state"] == "deleted"


def test_claim_never_expires_and_deleted_claim_fences_old_leases(tmp_path):
    # No time parameter exists on the claim, and after deletion a late registration without
    # a newer upload lease is refused, not accepted.
    orphan, _ = _put(tmp_path, b"%PDF late registration")
    client = FenceClient()
    old_lease = client.begin_upload()
    _apply(client, tmp_path)
    name, params = client.rpc_params[1]
    assert name == "claim_pdf_orphan_deletion" and set(params) == {"p_tenant_id", "p_source_sha256"}
    for lease in (None, old_lease):
        with pytest.raises(RuntimeError, match="fenced"):
            client.register(orphan, upload_lease=lease)
    assert orphan not in client.registered


def test_object_swapped_after_claim_is_not_unlinked_and_leaves_claim(tmp_path):
    # Same bytes, new inode (or missing): must not be unlinked, and ambiguous outcome stays claimed.
    sha, path = _put(tmp_path, b"%PDF swapped")
    client = FenceClient()
    old_lease = client.begin_upload()

    def swap(_):
        replacement = path.with_suffix(".new")
        replacement.write_bytes(path.read_bytes())
        os.replace(replacement, path)

    client.on_claim = swap
    out = _apply(client, tmp_path)
    assert out[0].outcome == "left_claimed:changed_or_missing" and path.exists()
    assert client.rows[sha]["state"] == "claimed"
    with pytest.raises(RuntimeError, match="fenced"):
        client.register(sha, upload_lease=old_lease)


@pytest.mark.parametrize(
    "exc_factory", [lambda: OSError("disk fell over"), lambda: KeyboardInterrupt()]
)
def test_failure_after_claim_leaves_claim_intact(tmp_path, monkeypatch, exc_factory):
    sha, path = _put(tmp_path, b"%PDF boom")
    client = FenceClient()
    old_lease = client.begin_upload()

    def boom(*_args):
        raise exc_factory()

    monkeypatch.setattr("ingest.pdf_reconciliation._verify_and_unlink", boom)
    with pytest.raises((OSError, KeyboardInterrupt)):
        _apply(client, tmp_path)
    assert path.exists() and client.rows[sha]["state"] == "claimed"
    with pytest.raises(RuntimeError, match="fenced"):
        client.register(sha, upload_lease=old_lease)


def test_db_error_on_mark_deleted_leaves_claim_intact(tmp_path):
    sha, path = _put(tmp_path, b"%PDF db err")
    client = FenceClient()
    old_lease = client.begin_upload()

    def db_fail(_sha):
        raise RuntimeError("db connection lost")

    client.on_mark_deleted = db_fail
    with pytest.raises(RuntimeError, match="db connection lost"):
        _apply(client, tmp_path)
    assert not path.exists() and client.rows[sha]["state"] == "claimed"
    with pytest.raises(RuntimeError, match="fenced"):
        client.register(sha, upload_lease=old_lease)


def test_batch_size_bounds_deletions_and_grace_floor(tmp_path):
    paths = [_put(tmp_path, b"PDF n" + bytes([48 + i]))[1] for i in range(3)]
    _apply(FenceClient(), tmp_path, batch_size=2)
    assert sum(p.exists() for p in paths) == 1
    with pytest.raises(ValueError):
        collect_orphans(FenceClient(), str(tmp_path), "t", grace_s=60)
    with pytest.raises(ValueError):
        recover_stale_claims(FenceClient(), str(tmp_path), "t", grace_s=60)


def test_recovery_releases_claim_only_for_intact_unregistered_object_and_keeps_watermark(tmp_path):
    sha, path = _put(tmp_path, b"%PDF crashed before unlink")
    client = FenceClient()
    old_lease = client.begin_upload()
    client.rows[sha] = {"state": "claimed", "generation": 3, "deleted_seq": old_lease + 1}
    client._seq = old_lease + 1
    dry = recover_stale_claims(client, str(tmp_path), "t")
    assert dry[0].outcome == "would_release" and client.rows[sha]["state"] == "claimed"
    out = _recover(client, tmp_path)
    assert out[0].outcome == "release" and path.exists()
    assert client.rows[sha]["state"] == "available"
    assert client.rows[sha]["deleted_seq"] > old_lease + 1
    with pytest.raises(RuntimeError, match="fenced"):
        client.register(sha, upload_lease=old_lease)


def test_recovery_finalises_when_crash_happened_after_unlink(tmp_path):
    sha, path = _put(tmp_path, b"%PDF crashed after unlink")
    path.unlink()
    client = FenceClient()
    client.rows[sha] = {"state": "claimed", "generation": 1, "deleted_seq": 1}
    client._seq = 1
    out = _recover(client, tmp_path)
    assert out[0].outcome == "finalise_deleted" and client.rows[sha]["state"] == "deleted"


def test_recovery_leaves_registered_missing_claim_in_place(tmp_path):
    sha, path = _put(tmp_path, b"%PDF registered missing")
    path.unlink()
    client = FenceClient(registered={sha})
    client.rows[sha] = {"state": "claimed", "generation": 1, "deleted_seq": 1}
    out = _recover(client, tmp_path)
    assert out[0].outcome == "left_claimed:registered"
    assert client.rows[sha]["state"] == "claimed"


def test_recovery_leaves_unverifiable_claims_in_place(tmp_path):
    young, _ = _put(tmp_path, b"%PDF young claim", age=False)
    reg, _ = _put(tmp_path, b"%PDF registered claim")
    client = FenceClient(registered={reg})
    for sha in (young, reg):
        client.rows[sha] = {"state": "claimed", "generation": 1, "deleted_seq": 1}
    out = {r.source_sha256: r.outcome for r in _recover(client, tmp_path)}
    assert out[young] == "left_claimed:too_recent" and out[reg] == "left_claimed:registered"
    assert set(client.rows) == {young, reg}


def test_recovery_and_collector_refuse_while_collector_lock_held(tmp_path):
    import fcntl

    sha, _ = _put(tmp_path, b"%PDF mid-collection")
    client = FenceClient()
    client.rows[sha] = {"state": "claimed", "generation": 1, "deleted_seq": 1}
    client._seq = 1
    fd = os.open(tmp_path / ".collector.t.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            _recover(client, tmp_path)
        with pytest.raises(RuntimeError, match="already running"):
            _apply(client, tmp_path)
    finally:
        os.close(fd)
    assert client.rows[sha]["state"] == "claimed"
    assert _recover(client, tmp_path)[0].outcome == "release"


def test_young_claim_is_not_released_by_recovery(tmp_path):
    from datetime import datetime

    sha, _ = _put(tmp_path, b"%PDF fresh claim")
    client = FenceClient()
    now = datetime.now(UTC).isoformat()
    client.rows[sha] = {"state": "claimed", "generation": 1, "deleted_seq": 1, "claimed_at": now}
    out = _recover(client, tmp_path)
    assert out[0].outcome == "left_claimed:young_claim" and client.rows[sha]["state"] == "claimed"
