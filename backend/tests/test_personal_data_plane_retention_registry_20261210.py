"""Personal-data plane registry with a REAL new-plane detector (2026-12-10).

Why: retention is only partly built (conversation retention column, 90d telemetry,
365d Qdrant memory vectors, 24h idle Redis session keys, ...). This file does NOT
build expiry. It pins, per personal-data plane, what expiry exists TODAY (with
file:line) or ``None`` ("none"), and fails when a plane appears that nobody has
classified, so an unreviewed store cannot silently grow.

REAL: the detectors scan the checked-in tree (supabase/migrations/*.sql CREATE
TABLE bodies, backend Qdrant collection constants, backend Redis f-string key
prefixes, graph user-node cypher files) and diff against REGISTRY. No fixtures.
Known limits of the detector (it is a tripwire, not a proof): it sees only
Postgres tables created in migrations with a personal key column, Qdrant
collections named *memory*/*brain*/*vault*/*episode*/*persona*/*skill*, Redis
prefixes built as f"prefix:{user_id|session_id|tenant_id|...}" in files that
mention redis, and the graph files below. Disk planes (compliance audit jsonl) are
registry-only because they have no code-level marker to scan.

Expiry cites were read from the files on 2026-12-10; a line shift in those files
does not fail this test (cites are documentation), but the plane set does.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"

CLEANUP = "backend/scripts/ops/cleanup_inactive_user_data.py"
TELEMETRY_90D = f"90d scheduled purge ({CLEANUP}:46, :229; celery_config.py:136)"
NO_JOB = None  # "none": no deletion/expiry mechanism found for this plane


def _t(plane, expiry, cite, *tables, exported_by_backend_export=False):
    return [
        dict(
            kind="postgres",
            key=t,
            plane=plane,
            expiry=expiry,
            cite=cite,
            exported=exported_by_backend_export,
        )
        for t in tables
    ]


REGISTRY: list[dict] = [
    # ---- conversation ----------------------------------------------------
    *_t(
        "conversation",
        NO_JOB,
        "retention_days column declared (supabase/migrations/20260712000000_add_retention_and_summary.sql:24, "
        "index :36 'for the auto-purge job') but no job reads it (cleanup_inactive_user_data.py never touches conversations)",
        "conversations",
    ),
    *_t(
        "conversation",
        TELEMETRY_90D,
        "chat_queries/chat_sessions in TELEMETRY/EXTENDED tables",
        "chat_queries",
        "chat_sessions",
    ),
    *_t(
        "conversation",
        "30d only for rows with user_id NULL (cleanup_inactive_user_data.py:389); owned rows none",
        "guru_session_summaries",
        "guru_session_summaries",
    ),
    # ---- memory ----------------------------------------------------------
    *_t(
        "memory",
        NO_JOB,
        "canonical_memories.expires_at column (20260911000000_create_canonical_memories.sql:37), "
        "judge sets it (services/canonical_memory/judge.py:530-538) but no scheduled purge",
        "canonical_memories",
        exported_by_backend_export=True,
    ),
    *_t(
        "memory",
        NO_JOB,
        "append-only audit/event ledger",
        "canonical_memory_events",
        exported_by_backend_export=True,
    ),
    *_t("memory", NO_JOB, "append-only audit ledger", "memory_audit_events"),
    *_t(
        "memory",
        NO_JOB,
        "legacy memory tables, 'protected while account is active' (docs/runbooks/RETENTION.md Verification 3)",
        "guru_memories",
        "guru_core_memory",
        "conversation_memories",
        "user_episodes",
        "user_personas",
        "user_scene_blocks",
        "user_skills",
        "pending_extractions",
        "memory_outbox",
    ),
    *_t(
        "memory",
        NO_JOB,
        "one-off backfill archive tables (20261119120000)",
        "guru_memories_tenant_backfill_archive_20261119",
        "guru_core_memory_tenant_backfill_archive_20261119",
        "guru_session_summaries_tenant_backfill_archive_20261119",
    ),
    *_t(
        "memory",
        "keeps newest 3 per user (supabase/migrations/20260826000000_memory_compaction_snapshots.sql:45)",
        "compaction snapshots",
        "memory_compaction_snapshots",
    ),
    *_t(
        "memory",
        NO_JOB,
        "compaction snapshots (canonical)",
        "canonical_memory_compaction_snapshots",
    ),
    *_t(
        "memory",
        NO_JOB,
        "consent/erasure evidence must outlive the data",
        "memory_consent_receipts",
        "memory_deletion_receipts",
        "restore_fence_mirror_receipts",
        exported_by_backend_export=False,
    ),
    # ---- comprehension signals / learning progress -----------------------
    *_t(
        "comprehension_signals",
        NO_JOB,
        "no expiry job; flag-gated feature (config.py seeker_comprehension_recovery_enabled=False)",
        "seeker_comprehension_signals",
        exported_by_backend_export=True,
    ),
    *_t(
        "learning_progress",
        NO_JOB,
        "no expiry job",
        "learning_path_progress",
        exported_by_backend_export=True,
    ),
    *_t(
        "learning_progress",
        NO_JOB,
        "no expiry job",
        "user_course_progress",
        "user_healing_progress",
        "user_retention_cards",
        "user_streaks",
        "study_notebooks",
        "notes",
        "meditation_sessions",
    ),
    # ---- second brain ciphertext ----------------------------------------
    *_t(
        "second_brain_ciphertext",
        NO_JOB,
        "ciphertext; protected (RETENTION.md Verification 3), erased only by crypto_shred",
        "user_brain_keys",
        "user_brain_nodes",
        "user_brain_edges",
    ),
    # ---- account / profile / telemetry / commerce -----------------------
    *_t(
        "profile",
        NO_JOB,
        "no expiry; profile cleanup only drives Qdrant inactivity",
        "user_profiles",
        exported_by_backend_export=True,
    ),
    *_t(
        "telemetry",
        TELEMETRY_90D,
        "TELEMETRY_TABLES / EXTENDED_TELEMETRY_TABLES",
        "telemetry_events",
        "feedback_events",
        "token_usage",
    ),
    *_t(
        "telemetry",
        NO_JOB,
        "retention_events/exit surveys/cancel flow: not in any purge list",
        "retention_events",
        "exit_surveys",
        "save_offers",
        "cancellations",
    ),
    *_t(
        "account_access",
        NO_JOB,
        "authorization/identity links",
        "user_roles",
        "assistant_access",
        "organization_memberships",
        "whatsapp_account_links",
        "push_subscriptions",
        "push_devices",
        "facilitator_followups",
    ),
    # Found by this detector on first run (2026-12-10): reviewer free-text notes keyed by user_id.
    *_t(
        "faculty_review_labels",
        NO_JOB,
        "supabase/migrations/20261007000000_faculty_answer_labels*.sql:47 (user_id, note<=2000 chars); "
        "no purge, not in /memory/export",
        "faculty_answer_labels",
    ),
    *_t(
        "launch_subscribers",
        "12 months (backend/tasks/retention_tasks.py:13-27; "
        "supabase/migrations/20261120120000_launch_updates_dpdp_controls.sql:133)",
        "waitlist_entries",
        "waitlist_entries",
    ),
    # ---- qdrant ----------------------------------------------------------
    dict(
        kind="qdrant",
        key="canonical_memory_vectors",
        plane="qdrant",
        expiry="365d inactive+stale",
        cite=f"{CLEANUP}:129,:134 ('memor' match)",
        exported=False,
    ),
    dict(
        kind="qdrant",
        key="global_memory",
        plane="qdrant",
        expiry=NO_JOB,
        cite=f"explicitly excluded from purge ({CLEANUP}:180)",
        exported=False,
    ),
    dict(
        kind="qdrant",
        key="second_brain_vault",
        plane="qdrant",
        expiry=NO_JOB,
        cite=f"explicitly excluded from purge ({CLEANUP}:180)",
        exported=False,
    ),
    # ---- redis -----------------------------------------------------------
    dict(
        kind="redis",
        key="session:",
        plane="caches",
        expiry="24h idle",
        cite=f"{CLEANUP}:103",
        exported=False,
    ),
    dict(
        kind="redis",
        key="ephemeral:",
        plane="caches",
        expiry="900s TTL + 24h idle",
        cite="backend/services/memory_service_v2.py:40, :667",
        exported=False,
    ),
    dict(
        kind="redis",
        key="fp_seen:",
        plane="caches",
        expiry="90d TTL",
        cite="backend/services/first_person_seen_store.py:23",
        exported=False,
    ),
    dict(
        kind="redis",
        key="anon_quota:",
        plane="caches",
        expiry="quota window PEXPIRE",
        cite="backend/services/anon_quota_redis.py:58",
        exported=False,
    ),
    dict(
        kind="redis",
        key="anon:",
        plane="caches",
        expiry="quota claim TTL",
        cite="backend/services/anon_quota_service.py:83,:158",
        exported=False,
    ),
    dict(
        kind="redis",
        key="mukthiguru:cache:",
        plane="caches",
        expiry="settex TTL (1h default)",
        cite="backend/services/cache/redis_adapter.py:338; constants.py:4",
        exported=False,
    ),
    dict(
        kind="redis",
        key="mukthiguru:user_cache_index:",
        plane="caches",
        expiry="same TTL as cache entries",
        cite="backend/services/cache/redis_adapter.py:337",
        exported=False,
    ),
    dict(
        kind="redis",
        key="mukthiguru:semcache:",
        plane="caches",
        expiry="semantic_cache_ttl",
        cite="backend/services/cache/semantic_adapter.py:287",
        exported=False,
    ),
    dict(
        kind="redis",
        key="rl:chat:",
        plane="caches",
        expiry="EXPIRE 2x refill window",
        cite="backend/app/middleware/rate_limit.py:30",
        exported=False,
    ),
    dict(
        kind="redis",
        key="turn_counter:",
        plane="caches",
        expiry="7200s",
        cite="backend/app/api/memory.py:660",
        exported=False,
    ),
    dict(
        kind="redis",
        key="coalesce:",
        plane="caches",
        expiry="ttl+10s lock/result",
        cite="backend/app/coalescer.py:157",
        exported=False,
    ),
    # ---- graph -----------------------------------------------------------
    dict(
        kind="graph",
        key="backend/services/memory_service_v2.py",
        plane="graph",
        expiry=NO_JOB,
        cite="User/GlobalMemory nodes; erased only via account erasure (docs/operations/memory-plane-inventory.json)",
        exported=False,
    ),
    dict(
        kind="graph",
        key="backend/app/api/memory.py",
        plane="graph",
        expiry=NO_JOB,
        cite="user memory API graph writes",
        exported=False,
    ),
    dict(
        kind="graph",
        key="backend/services/personalization/cascade_erasure.py",
        plane="graph",
        expiry=NO_JOB,
        cite="erasure deletes User nodes",
        exported=False,
    ),
    dict(
        kind="graph",
        key="backend/services/guru_brain/guru_kg_service.py",
        plane="graph",
        expiry=NO_JOB,
        cite="user-linked KG nodes",
        exported=False,
    ),
    # ---- disk ------------------------------------------------------------
    dict(
        kind="disk",
        key="compliance_audit_*.jsonl",
        plane="compliance_audit_files",
        expiry="90d (backend/services/compliance_logger.py:294)",
        cite="registry-only, not scannable",
        exported=False,
    ),
]

# Detected-but-not-personal-plane items, each with a reason (explicit, reviewable).
EXEMPT = {
    "redis": {
        "echo:": "demo string in llm_gateway __main__, not a Redis key",
        "user:": "graph node-id string in memory_service_v2, not a Redis key",
        "askmukthiguru:global-memory:": "uuid5 seed, not a Redis key",
    },
    "graph": {"backend/app/db/seed_ontology.py": "ontology seed, no personal data"},
}

PERSONAL_KEY_COLS = ("user_id", "session_id", "email", "phone")


def registered(kind: str) -> set[str]:
    return {r["key"] for r in REGISTRY if r["kind"] == kind}


# --------------------------- detectors ------------------------------------
def detect_postgres_tables() -> set[str]:
    out: set[str] = set()
    for f in sorted((ROOT / "supabase" / "migrations").glob("*.sql")):
        s = f.read_text(errors="ignore")
        for m in re.finditer(r"create\s+table\s+(?:if\s+not\s+exists\s+)?([\w.\"]+)\s*\(", s, re.I):
            name = m.group(1).replace('"', "")
            if name.lower().startswith(("auth.", "storage.", "cron.")):
                continue
            depth, i = 1, m.end()
            while i < len(s) and depth:
                depth += (s[i] == "(") - (s[i] == ")")
                i += 1
            body = s[m.end() : i - 1]
            cols = [c for c in PERSONAL_KEY_COLS if re.search(rf'^\s*"?{c}"?\s', body, re.I | re.M)]
            if cols:
                out.add(name.split(".")[-1])
    return out


def detect_qdrant_collections() -> set[str]:
    pat = re.compile(r"""collection[a-z_]*\s*(?::\s*str\s*)?=\s*["']([a-z_0-9]+)["']""", re.I)
    personal = re.compile(r"memory|brain|vault|episode|persona|skill|comprehens", re.I)
    out: set[str] = set()
    for p in (BACKEND / "app").rglob("*.py"):
        out |= {n for n in pat.findall(p.read_text(errors="ignore")) if personal.search(n)}
    for p in (BACKEND / "services").rglob("*.py"):
        out |= {n for n in pat.findall(p.read_text(errors="ignore")) if personal.search(n)}
    return out


_REDIS_KEY = re.compile(
    r"""f["']((?:[A-Za-z_][\w-]*:)+?)\{+[^}"']*?(?:user_id|session_id|sid|uid|tenant_id|user|subject)[^}"']*\}"""
)


def detect_redis_prefixes() -> set[str]:
    out: set[str] = set()
    for sub in ("app", "services", "tasks", "rag"):
        for p in (BACKEND / sub).rglob("*.py"):
            s = p.read_text(errors="ignore")
            if "redis" in s.lower():
                out |= set(_REDIS_KEY.findall(s))
    return out


def detect_graph_files() -> set[str]:
    pat = re.compile(r"HAS_MEMORY|\(\w*:User\b")
    out: set[str] = set()
    for sub in ("app", "services", "rag", "tasks"):
        for p in (BACKEND / sub).rglob("*.py"):
            if pat.search(p.read_text(errors="ignore")):
                out.add(str(p.relative_to(ROOT)))
    return out


def unregistered(kind: str, found: set[str]) -> list[str]:
    return sorted(found - registered(kind) - set(EXEMPT.get(kind, {})))


def _fail_msg(kind: str, missing: list[str]) -> str:
    return (
        f"UNREGISTERED personal-data {kind} plane(s): {missing}. Add an entry to REGISTRY in "
        "backend/tests/test_personal_data_plane_retention_registry_20261210.py with its current "
        "expiry (file:line) or None, plus erasure/export coverage review. If it is not personal "
        "data, add it to EXEMPT with a reason."
    )


# ------------------------------- tests ------------------------------------
def test_every_postgres_personal_table_is_registered():
    found = detect_postgres_tables()
    assert len(found) > 40, "detector found suspiciously few tables; scan is broken"
    assert not unregistered("postgres", found), _fail_msg(
        "postgres", unregistered("postgres", found)
    )


def test_every_qdrant_personal_collection_is_registered():
    found = detect_qdrant_collections()
    assert {"canonical_memory_vectors", "second_brain_vault", "global_memory"} <= found
    assert not unregistered("qdrant", found), _fail_msg("qdrant", unregistered("qdrant", found))


def test_every_redis_personal_prefix_is_registered():
    found = detect_redis_prefixes()
    assert {"fp_seen:", "ephemeral:", "anon_quota:"} <= found, f"detector broken: {found}"
    assert not unregistered("redis", found), _fail_msg("redis", unregistered("redis", found))


def test_every_graph_user_file_is_registered():
    found = detect_graph_files()
    assert "backend/services/memory_service_v2.py" in found
    assert not unregistered("graph", found), _fail_msg("graph", unregistered("graph", found))


def test_registry_has_no_stale_postgres_or_qdrant_entries():
    stale_pg = sorted(registered("postgres") - detect_postgres_tables())
    assert not stale_pg, f"registry lists tables absent from migrations: {stale_pg}"
    stale_q = sorted(registered("qdrant") - detect_qdrant_collections())
    assert not stale_q, f"registry lists Qdrant collections absent from code: {stale_q}"


def test_registry_entries_are_well_formed_and_cover_required_planes():
    planes = {r["plane"] for r in REGISTRY}
    assert {
        "conversation",
        "memory",
        "comprehension_signals",
        "learning_progress",
        "second_brain_ciphertext",
        "caches",
        "qdrant",
        "graph",
    } <= planes
    for r in REGISTRY:
        assert r["expiry"] is None or isinstance(r["expiry"], str)
        assert r["cite"], r
    keys = [(r["kind"], r["key"]) for r in REGISTRY]
    assert len(keys) == len(set(keys)), "duplicate registry entry"


def test_new_plane_is_caught_RED_proof_remove_one_entry(monkeypatch):
    """RED proof kept in-suite: drop one entry and the detector must fail with the dev message."""
    victim = "user_streaks"
    assert victim in registered("postgres")
    monkeypatch.setattr(
        "tests.test_personal_data_plane_retention_registry_20261210.REGISTRY",
        [r for r in REGISTRY if r["key"] != victim],
    )
    import tests.test_personal_data_plane_retention_registry_20261210 as me

    missing = me.unregistered("postgres", me.detect_postgres_tables())
    assert victim in missing, "removing a registry entry must make the detector fail"
    assert "Add an entry to REGISTRY" in me._fail_msg("postgres", missing)
