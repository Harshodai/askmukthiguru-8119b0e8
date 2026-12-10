"""Unit tests for CorpusTakedownEngine (PROD-DATA-01).

Tests atomic cross-store revocation across Qdrant, Redis, Supabase, and audit logs.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from services.corpus_takedown import CorpusTakedownEngine


class DummyPoint:
    def __init__(self, point_id, payload=None):
        self.id = point_id
        self.payload = payload


class FakeRedis:
    """Minimal real-semantics Redis: SCAN honours match, DELETE really deletes."""

    def __init__(self, data):
        self.data = dict(data)

    def scan(self, cursor=0, match="*", count=100):
        import fnmatch

        return 0, [k for k in self.data if fnmatch.fnmatch(k, match)]

    def get(self, key):
        v = self.data.get(key)
        return v if isinstance(v, str) else None

    def sismember(self, key, member):
        return isinstance(self.data.get(key), set) and member in self.data[key]

    def srem(self, key, member):
        self.data[key].discard(member)

    def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    def exists(self, *keys):
        return sum(1 for k in keys if k in self.data)


class FakeSupabase:
    """message_citations table fake: select/in_/order/range/update chain over rows."""

    def __init__(self, rows):
        self.rows = rows
        self._ids = None
        self._update = None

    def table(self, _name):
        return self

    def select(self, *_a):
        self._update = None
        return self

    def update(self, values):
        self._update = values
        return self

    def in_(self, col, values):
        self._col, self._ids = col, list(values)
        return self

    def order(self, *_a):
        return self

    def range(self, a, b):
        self._range = (a, b)
        return self

    def execute(self):
        hit = [r for r in self.rows if r[self._col] in self._ids]
        if self._update:
            for r in hit:
                r.update(self._update)
        return SimpleNamespace(data=[dict(r) for r in hit])


def _qdrant(points):
    q = MagicMock()
    q.retrieve.side_effect = lambda collection_name=None, ids=None, **_: [
        DummyPoint(i, points[i]) for i in ids
    ]
    q.scroll.return_value = ([DummyPoint(i) for i in points], None)
    return q


_Q = ("c1",)  # explicit collections: alias discovery has its own disposable test


def test_takedown_dry_run(tmp_path):
    """Dry run should find matching points and keys without mutating any store."""
    mock_qdrant = _qdrant({"point-uuid-2": {}})
    fake_redis = FakeRedis({"mukthiguru:cache:item1": '{"answer": "video_test_123"}'})
    audit_file = tmp_path / "takedown.jsonl"
    engine = CorpusTakedownEngine(
        qdrant_client=mock_qdrant,
        redis_client=fake_redis,
        supabase_client=FakeSupabase([]),
        audit_log_path=audit_file,
    )

    report = engine.takedown("video_test_123", "owner legal request", dry_run=True, collections=_Q)

    assert report["dry_run"] is True
    assert report["qdrant"]["matched_points"] == 1
    assert report["qdrant"]["quarantined_points"] == 0
    assert mock_qdrant.set_payload.call_count == 0
    assert report["redis"]["flushed_keys"] == 1
    assert "mukthiguru:cache:item1" in fake_redis.data
    assert not audit_file.exists()


def test_takedown_apply(tmp_path):
    """Apply mode mutates every store, verifies readback, and writes the receipt."""
    quarantined = {"quality_status": "quarantined", "rights_status": "revoked"}
    mock_qdrant = _qdrant({"p1": quarantined, "p2": quarantined})
    fake_redis = FakeRedis({"mukthiguru:cache:hit": "Teaching quote from video_test_456"})
    rows = [
        {"id": 101, "video_id": "video_test_456", "withdrawn_by_source": False},
        {"id": 102, "video_id": "video_test_456", "withdrawn_by_source": False},
    ]
    audit_file = tmp_path / "audit" / "takedown.jsonl"
    engine = CorpusTakedownEngine(
        qdrant_client=mock_qdrant,
        redis_client=fake_redis,
        supabase_client=FakeSupabase(rows),
        audit_log_path=audit_file,
    )

    report = engine.takedown("video_test_456", "copyright claim", collections=_Q)

    assert report["success"] is True
    assert report["qdrant"]["quarantined_points"] == 2
    mock_qdrant.set_payload.assert_called_once()
    payload_written = mock_qdrant.set_payload.call_args[1]["payload"]
    assert payload_written["quality_status"] == "quarantined"
    assert payload_written["rights_status"] == "revoked"
    assert "copyright claim" in payload_written["quarantine_reason"]
    assert report["redis"]["flushed_keys"] == 1
    assert "mukthiguru:cache:hit" not in fake_redis.data
    assert all(r["withdrawn_by_source"] for r in rows)
    assert report["audit_persisted"] is True
    assert "video_test_456" in audit_file.read_text()


class FilteringQdrant:
    """Qdrant fake whose scroll really applies must-conditions to stored payloads."""

    def __init__(self, store):
        self.store = store  # id -> payload

    def scroll(self, collection_name, scroll_filter, limit, offset, **_):
        conds = [(c.key, c.match.value) for c in scroll_filter.must]
        hit = [DummyPoint(i) for i, p in self.store.items() if all(p.get(k) == v for k, v in conds)]
        return hit, None

    def retrieve(self, collection_name=None, ids=None, **_):
        return [DummyPoint(i, self.store[i]) for i in ids]

    def set_payload(self, collection_name, payload, points, wait):
        for i in points:
            self.store[i].update(payload)


def _fp_engine(tmp_path, store):
    return CorpusTakedownEngine(
        qdrant_client=FilteringQdrant(store),
        redis_client=FakeRedis({}),
        supabase_client=FakeSupabase([]),
        audit_log_path=tmp_path / "a.jsonl",
    )


def test_frozen_legacy_collection_without_scope_payload_is_taken_down(tmp_path):
    """FP points carry no tenant/corpus fields; default scope must still quarantine them."""
    store = {"p1": {"video_id": "vidX"}, "p2": {"video_id": "vidX"}}
    engine = _fp_engine(tmp_path, store)
    report = engine.takedown(
        "vidX",
        "legal",
        collections=("first_person_v13_shadow",),
        tenant_id="oneness",
        corpus_id="askmukthiguru",
    )
    assert report["success"] is True
    assert report["qdrant"]["matched_by_collection"] == {"first_person_v13_shadow": 2}
    assert all(p["quality_status"] == "quarantined" for p in store.values())


def test_frozen_legacy_collection_refuses_other_scope(tmp_path):
    store = {"p1": {"video_id": "vidX"}}
    engine = _fp_engine(tmp_path, store)
    report = engine.takedown(
        "vidX",
        "legal",
        collections=("first_person_v13_shadow",),
        tenant_id="other-tenant",
        corpus_id="other-corpus",
    )
    assert report["success"] is False
    assert "quality_status" not in store["p1"]


def test_citation_rows_with_unknown_scope_are_withdrawn(tmp_path):
    rows = [
        {
            "id": 1,
            "video_id": "vidX",
            "message_id": None,
            "span_id": None,
            "withdrawn_by_source": False,
        }
    ]
    engine = CorpusTakedownEngine(
        qdrant_client=FilteringQdrant({}),
        redis_client=FakeRedis({}),
        supabase_client=FakeSupabase(rows),
        audit_log_path=tmp_path / "a.jsonl",
    )
    report = engine.takedown(
        "vidX", "legal", collections=("c1",), tenant_id="oneness", corpus_id="askmukthiguru"
    )
    assert report["database"]["marked_withdrawn"] == 1
    assert rows[0]["withdrawn_by_source"] is True


class _AutoQdrant(FilteringQdrant):
    """Adds the alias/collection listing used by auto-resolution."""

    def get_collections(self):
        return SimpleNamespace(
            collections=[
                SimpleNamespace(name="first_person_v13_shadow"),
                SimpleNamespace(name="chat_search"),
            ]
        )


def test_auto_resolved_frozen_collection_is_skipped_for_foreign_scope(tmp_path, monkeypatch):
    from app.config import settings
    from services import qdrant_aliases

    monkeypatch.setattr(settings, "first_person_collection", "first_person_v13_shadow")
    monkeypatch.setattr(
        qdrant_aliases.QdrantAliasManager, "list_aliases", lambda self: {}, raising=True
    )
    store = {"p1": {"video_id": "vidX", "tenant_id": "t2", "corpus_id": "c2"}}
    engine = CorpusTakedownEngine(
        qdrant_client=_AutoQdrant(store),
        redis_client=FakeRedis({}),
        supabase_client=FakeSupabase([]),
        audit_log_path=tmp_path / "a.jsonl",
    )
    report = engine.takedown("vidX", "legal", tenant_id="t2", corpus_id="c2")
    skipped = [x["collection"] for x in report["qdrant"]["skipped_frozen"]]
    assert "first_person_v13_shadow" in skipped
    assert report["success"] is True
    assert store["p1"]["quality_status"] == "quarantined"


def test_explicit_frozen_collection_with_foreign_scope_still_refuses(tmp_path):
    store = {"p1": {"video_id": "vidX"}}
    report = _fp_engine(tmp_path, store).takedown(
        "vidX", "legal", collections=("first_person_v13_shadow",), tenant_id="t2", corpus_id="c2"
    )
    assert report["success"] is False
    assert report["qdrant"]["skipped_frozen"] == []


class _LedgerTable:
    """In-memory PostgREST chain for public.governance_audit_ledger."""

    def __init__(self, store, op=None, row=None, drop=False):
        self.store, self.op, self.row, self.filters, self.drop = store, op, row, [], drop

    def insert(self, row):
        return _LedgerTable(self.store, "insert", row, self.drop)

    def select(self, _cols):
        return _LedgerTable(self.store, "select", drop=self.drop)

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def execute(self):
        import json

        if self.op == "insert":
            row = {"id": len(self.store) + 1, **json.loads(json.dumps(self.row))}
            if not self.drop:
                self.store.append(row)
            return SimpleNamespace(data=[row])
        return SimpleNamespace(
            data=[r for r in self.store if all(r.get(k) == v for k, v in self.filters)]
        )


class _LedgerClient:
    def __init__(self, drop=False):
        self.store: list[dict] = []
        self.drop = drop

    def table(self, name):
        assert name == "governance_audit_ledger"
        return _LedgerTable(self.store, drop=self.drop)


def _db_receipt_engine(ledger):
    return CorpusTakedownEngine(
        qdrant_client=FilteringQdrant({"p1": {"video_id": "vidX"}}),
        redis_client=FakeRedis({}),
        supabase_client=FakeSupabase([]),
        ledger_client=ledger,
    )


def _take(engine):
    return engine.takedown(
        "vidX",
        "legal",
        collections=("first_person_v13_shadow",),
        tenant_id="oneness",
        corpus_id="askmukthiguru",
    )


def test_receipt_defaults_to_durable_ledger_row():
    """Decision 2026-12-08: no local file by default; Railway wipes disk on redeploy."""
    ledger = _LedgerClient()
    report = _take(_db_receipt_engine(ledger))
    assert report["success"] is True and report["audit_persisted"] is True
    assert [(r["kind"], r["subject"]) for r in ledger.store] == [("corpus_takedown", "vidX")]
    assert ledger.store[0]["payload"]["qdrant"]["matched_by_collection"] == {
        "first_person_v13_shadow": 1
    }


def test_receipt_store_that_drops_the_row_is_not_success():
    report = _take(_db_receipt_engine(_LedgerClient(drop=True)))
    assert report["audit_persisted"] is False
    assert report["success"] is False


def test_unreachable_receipt_store_is_not_success(monkeypatch):
    import services.corpus_takedown as mod

    def unavailable():
        raise mod.governance_ledger.GovernanceLedgerUnavailable("down")

    monkeypatch.setattr(mod.governance_ledger, "default_client", unavailable)
    report = _take(_db_receipt_engine(None))
    assert report["success"] is False
    assert report["audit_error"] == "GovernanceLedgerUnavailable"


def test_takedown_propagates_to_memgraph_and_okf(tmp_path):
    quarantined = {"quality_status": "quarantined", "rights_status": "revoked"}
    mock_qdrant = _qdrant({"p1": quarantined})
    fake_redis = FakeRedis({})

    class _MemgraphSession:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def run(self, cypher, **params):
            self.calls.append((cypher, params))
            res = MagicMock()
            if "RETURN count(n) AS cnt" in cypher:
                res.single.return_value = {"cnt": 2}
            elif "RETURN count(r) AS cnt" in cypher:
                res.single.return_value = {"cnt": 1}
            elif "remaining" in cypher:
                res.single.return_value = {"remaining": 0}
            else:
                res.single.return_value = {"cnt": 0}
            return res

    mg_session = _MemgraphSession()
    mg_driver = SimpleNamespace(session=lambda: mg_session)

    okf_dir = tmp_path / "okf"
    (okf_dir / "shared").mkdir(parents=True)
    okf_file = okf_dir / "shared" / "note.md"
    okf_file.write_text(
        "---\n"
        "type: teaching\n"
        "title: Taken Down Teaching\n"
        "tenant_id: oneness\n"
        "corpus_id: askmukthiguru\n"
        "source: https://www.youtube.com/watch?v=vid_take_999\n"
        "rights_status: licensed\n"
        "---\n\n"
        "Content to quarantine.\n",
        encoding="utf-8",
    )
    compiled_file = okf_dir / "compiled.json"
    compiled_file.write_text(
        '{"version":2,"entries":[{"title":"Taken Down Teaching"}]}', encoding="utf-8"
    )

    engine = CorpusTakedownEngine(
        qdrant_client=mock_qdrant,
        redis_client=fake_redis,
        supabase_client=FakeSupabase([]),
        audit_log_path=tmp_path / "takedown.jsonl",
        memgraph_driver=mg_driver,
        okf_dir=okf_dir,
    )
    report = engine.takedown(
        "vid_take_999",
        "rights revoked",
        collections=_Q,
        tenant_id="oneness",
        corpus_id="askmukthiguru",
    )
    assert report["success"] is True
    assert report["memgraph"]["quarantined_nodes"] == 2
    assert report["memgraph"]["quarantined_edges"] == 1
    assert report["okf"]["quarantined_entries"] == 1
    assert not okf_file.exists()
    revoked_copy = okf_dir / "staging" / "_revoked" / "note.md"
    assert revoked_copy.exists()
    assert "rights_status: revoked" in revoked_copy.read_text(encoding="utf-8")
    # compiled.json is a tracked runtime artifact (AGENTS.md X3): it must survive,
    # lose the revoked entry, and gain an adjacent `.revoked` marker.
    assert compiled_file.exists()
    assert json.loads(compiled_file.read_text(encoding="utf-8"))["entries"] == []
    marker = okf_dir / "compiled.json.revoked"
    assert marker.exists()
    assert "note.md" in json.loads(marker.read_text(encoding="utf-8"))["files"]
