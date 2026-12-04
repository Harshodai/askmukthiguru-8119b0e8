"""Static checks on the research-collections migration (Lane 5).

Real: the migration file text. NOT proven here: that Postgres accepts it or that RLS/grants behave
as written -- that needs the disposable-Postgres run, which these string checks do not replace.
"""

from pathlib import Path

SQL = (
    Path(__file__).resolve().parents[2]
    / "supabase/migrations/20261204090000_research_collections.sql"
).read_text()


def test_tables_are_service_role_only_with_rls():
    for table in ("research_collections", "research_collection_items"):
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in SQL
    assert "FROM PUBLIC, anon, authenticated" in SQL
    grant = SQL[SQL.index("GRANT ") :]
    assert "TO service_role" in grant and "anon" not in grant.split("TO service_role")[1]


def test_tenant_is_required_and_tied_to_organization_and_items_cannot_cross_tenants():
    assert "tenant_id text NOT NULL" in SQL
    assert "tenant_id = 'org_' || organization_id::text" in SQL
    assert "FOREIGN KEY (collection_id, tenant_id)" in SQL


def test_only_references_are_stored_never_teaching_text():
    # Withdrawal works by construction only while no evidence text column exists.
    assert "evidence_id text" in SQL
    assert not any(col in SQL for col in ("text_body", " excerpt", "content text", "verbatim"))
