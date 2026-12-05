"""Contract checks for DB-enforced restore-aware direct-read fencing (§26.5.6)."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (
    REPO_ROOT / "supabase" / "migrations" / "20261205110000_restore_fence_personal_data_reads.sql"
)
RPC_MIGRATION = (
    REPO_ROOT / "supabase" / "migrations" / "20261205120000_restore_fence_memory_rpc.sql"
)
MEMORY_RELATION_MIGRATION = (
    REPO_ROOT / "supabase" / "migrations" / "20261205130000_restore_fence_memory_relation_reads.sql"
)
TABLES = (
    "profiles",
    "user_profiles",
    "conversations",
    "chat_messages",
    "message_citations",
)


def test_restore_read_helper_fails_closed_and_is_not_client_writable() -> None:
    sql = MIGRATION.read_text(encoding="utf-8")
    helper = sql.split("CREATE OR REPLACE FUNCTION public.personal_data_serving_allowed()", 1)[1]
    helper = helper.split("$$;", 1)[0]

    assert "SECURITY DEFINER" in helper
    assert "SET search_path = ''" in helper
    assert "public.restore_serving_fence" in helper
    assert "f.state = 'clear'" in helper
    assert "COALESCE(" in helper and "false" in helper
    assert "REVOKE ALL ON FUNCTION public.personal_data_serving_allowed() FROM PUBLIC, anon" in sql
    assert (
        "GRANT EXECUTE ON FUNCTION public.personal_data_serving_allowed() TO authenticated, service_role"
        in sql
    )


def test_every_direct_personal_read_has_a_restrictive_authenticated_fence() -> None:
    sql = MIGRATION.read_text(encoding="utf-8")
    for table in TABLES:
        pattern = (
            rf"CREATE POLICY restore_fence_{table}_read ON public\.{table}\s+"
            r"AS RESTRICTIVE FOR SELECT TO authenticated\s+"
            r"USING \(\(SELECT public\.personal_data_serving_allowed\(\)\)\)"
        )
        assert re.search(pattern, sql, re.IGNORECASE), f"missing restore fence for {table}"


def test_migration_leaves_existing_owner_write_and_delete_policies_untouched() -> None:
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    assert "drop policy" in sql  # only idempotently replaces this migration's own policies
    assert "drop policy if exists restore_fence_" in sql
    assert not re.search(r"drop policy(?! if exists restore_fence_)", sql)
    assert not re.search(r"create policy[^;]+for\s+(?:all|insert|update|delete)", sql, re.S)
    assert "grant" not in sql.replace(
        "grant execute on function public.personal_data_serving_allowed() to authenticated, service_role;",
        "",
    ).replace(
        "revoke all on function public.personal_data_serving_allowed() from public, anon;", ""
    )


def test_browser_memory_rpc_fails_closed_without_changing_signature_or_grants() -> None:
    sql = RPC_MIGRATION.read_text(encoding="utf-8")
    definition = sql.split("CREATE OR REPLACE FUNCTION public.match_user_memories(", 1)[1]
    definition = definition.split("$$;", 1)[0]

    assert "p_query_embedding public.vector(1024)" in definition
    assert "p_k integer" in definition
    assert "p_min_sim double precision" in definition
    assert "RETURNS TABLE (id uuid, content text, similarity double precision)" in definition
    assert "SECURITY DEFINER" in definition
    assert "SET search_path = ''" in definition
    assert "IF NOT public.personal_data_serving_allowed() THEN" in definition
    assert "RAISE EXCEPTION 'restore_replay_incomplete'" in definition
    executable_sql = re.sub(r"--[^\n]*", "", sql).upper()
    assert not re.search(r"\b(?:GRANT|REVOKE)\b", executable_sql)


def test_authenticated_owner_scoped_memory_relations_are_fenced_for_select_only() -> None:
    sql = MEMORY_RELATION_MIGRATION.read_text(encoding="utf-8")
    tables = (
        "guru_memories",
        "canonical_memories",
        "user_streaks",
        "guru_core_memory",
        "guru_session_summaries",
        "chat_sessions",
        "memory_consent_receipts",
    )
    for table in tables:
        pattern = (
            rf"CREATE POLICY restore_fence_{table}_read ON public\.{table}\s+"
            r"AS RESTRICTIVE FOR SELECT TO authenticated\s+"
            r"USING \(\(SELECT public\.personal_data_serving_allowed\(\)\)\)"
        )
        assert re.search(pattern, sql, re.IGNORECASE), f"missing restore fence for {table}"
    lowered = sql.lower()
    assert not re.search(r"create policy[^;]+for\s+(?:all|insert|update|delete)", lowered, re.S)
    assert not re.search(r"\b(?:grant|revoke)\b", re.sub(r"--[^\n]*", "", lowered))
