"""Every user-keyed table must be erased by account deletion, or say in writing why not.

Why (privacy-erasure audit, 2026-12-08): tables kept being added with a ``user_id`` column and no
FK to ``auth.users``, so ``delete-my-account`` silently left personal rows behind (the 2026-11-19
backfill archives, ``token_usage``). This guard replays ``supabase/migrations`` in order, finds
every live ``public`` table with a ``user_id`` column, and requires one of:
  1. the Edge handler deletes it (``DeleteTable`` union or a ``.from('<table>')...delete()``), or
  2. ``user_id`` references ``auth.users`` with ``ON DELETE CASCADE``, or
  3. an entry in ``EXEMPT`` below with the reason.
Static check over repo files. Cross-checked against the production schema on 2026-12-08: it sees
every prod user_id table except ``user_brain_keys_archive_20261119``, which was created by hand
outside migrations (owner decision pending: "retain until owner decision; do not drop").
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "supabase" / "migrations"
HANDLER = ROOT / "supabase" / "functions" / "delete-my-account" / "handler.ts"

EXEMPT = {
    "telemetry_events": "FK to auth.users is ON DELETE SET NULL: rows are kept de-identified",
    "restore_fence_mirror_receipts": (
        "deleted by trigger restore_fence_guard_receipt_deletion together with its parent "
        "memory_deletion_receipts row, which the handler deletes"
    ),
    "guru_core_memory_dedup_archive_20261119": (
        "PENDING OWNER DECISION (2026-12-08): 2 rows, 1 user in prod; drop in a new migration "
        "or add to the handler. Not covered by account deletion until then"
    ),
}

_NAME = r'(?:public\.)?"?(\w+)"?'
_CREATE = re.compile(
    rf"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}\s*\((.*?)\)\s*;",
    re.I | re.S,
)
_LIKE = re.compile(rf"^\s*LIKE\s+{_NAME}", re.I)
_DROP = re.compile(rf"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_NAME}", re.I)
_RENAME = re.compile(
    rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_NAME}\s+RENAME\s+TO\s+\"?(\w+)\"?", re.I
)
_ADD_COL = re.compile(
    rf"ALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?{_NAME}\s+ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"user_id\b([^;]*)",
    re.I,
)
_ADD_FK = re.compile(
    rf"ALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?{_NAME}\s+ADD\s+CONSTRAINT\s+\w+\s+FOREIGN\s+KEY\s*"
    r"\(\s*user_id\s*\)\s*REFERENCES\s+auth\.users[^;]*?ON\s+DELETE\s+CASCADE",
    re.I,
)
_CASCADE = re.compile(r"REFERENCES\s+auth\.users[^,]*?ON\s+DELETE\s+CASCADE", re.I)


def _user_tables() -> dict[str, bool]:
    """Live public tables with a user_id column -> True when user_id cascades from auth.users."""
    tables: dict[str, dict] = {}
    for path in sorted(MIGRATIONS.glob("*.sql")):
        sql = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
        events = [(m.start(), "create", m) for m in _CREATE.finditer(sql)]
        events += [(m.start(), "drop", m) for m in _DROP.finditer(sql)]
        events += [(m.start(), "rename", m) for m in _RENAME.finditer(sql)]
        events += [(m.start(), "addcol", m) for m in _ADD_COL.finditer(sql)]
        events += [(m.start(), "addfk", m) for m in _ADD_FK.finditer(sql)]
        for _, kind, m in sorted(events, key=lambda e: e[0]):
            name = m.group(1)
            if kind == "create":
                body = m.group(2)
                like = _LIKE.search(body)
                if like and like.group(1) in tables:
                    src = tables[like.group(1)]
                    tables[name] = {"user": src["user"], "cascade": False}  # LIKE copies no FKs
                    continue
                line = re.search(r"^\s*\"?user_id\"?\s+[^\n]*", body, re.M | re.I)
                tables[name] = {
                    "user": line is not None,
                    "cascade": bool(line and _CASCADE.search(line.group(0))),
                }
            elif kind == "drop":
                tables.pop(name, None)
            elif kind == "rename" and name in tables:
                tables[m.group(2)] = tables.pop(name)
            elif kind == "addcol" and name in tables:
                tables[name]["user"] = True
                tables[name]["cascade"] |= bool(_CASCADE.search(m.group(2)))
            elif kind == "addfk" and name in tables:
                tables[name]["cascade"] = True
    return {n: t["cascade"] for n, t in tables.items() if t["user"]}


def _handler_tables() -> set[str]:
    src = HANDLER.read_text(encoding="utf-8")
    union = src.split("export const", 1)[0]
    covered = set(re.findall(r"\|\s*'(\w+)'", union))
    # Explicit helpers such as deleteConversations: .from('x') followed by .delete() in one chain.
    covered |= set(re.findall(r"\.from\('(\w+)'\)\s*\.delete\(", src))
    return covered


def test_every_user_table_is_erased_or_exempt():
    handled = _handler_tables()
    missing = sorted(
        name
        for name, cascades in _user_tables().items()
        if not cascades and name not in handled and name not in EXEMPT
    )
    assert not missing, (
        f"user_id tables not erased by delete-my-account and not exempt: {missing}. "
        "Add them to the handler, give user_id ON DELETE CASCADE to auth.users, or add a "
        "written reason to EXEMPT."
    )


def test_exemptions_are_not_stale():
    live = _user_tables()
    stale = sorted(name for name in EXEMPT if name not in live)
    assert not stale, f"EXEMPT names tables that no longer exist with user_id: {stale}"


def test_scanner_sees_known_cases():
    # Guards the guard: a parser regression must not silently pass everything.
    live = _user_tables()
    assert live.get("study_notebooks") is True  # inline ON DELETE CASCADE
    assert live.get("token_usage") is False  # text user_id, no FK
    assert "guru_memories_tenant_backfill_archive_20261119" not in live  # dropped 20261119135236
    assert live.get("guru_core_memory_dedup_archive_20261119") is False  # LIKE copy, no FK
    handled = _handler_tables()
    assert {"conversations", "token_usage", "guru_memories"} <= handled
