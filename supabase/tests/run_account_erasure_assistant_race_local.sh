#!/usr/bin/env bash
set -euo pipefail

# Starts an isolated loopback-only Homebrew PostgreSQL cluster under /tmp,
# applies the actual migration, and tests both sides of the FK lock race.
# No Docker, hosted services, project credentials, or persistent DB files.

repo_root="$(rtk git rev-parse --show-toplevel)"
work_dir="$(rtk mktemp -d /tmp/amg-assistant-erasure.XXXXXX)"
pgdata="$work_dir/pgdata"
socket_dir="$work_dir/socket"
db_user="$(rtk id -un)"
server_started=0

cleanup() {
    if [[ "$server_started" == "1" ]]; then
        rtk pg_ctl -D "$pgdata" -m immediate -w stop >/dev/null
    fi
    rtk rm -rf "$work_dir"
}
trap cleanup EXIT INT TERM

rtk mkdir "$socket_dir"
rtk initdb -D "$pgdata" -A trust --no-locale -U "$db_user" >/dev/null
rtk pg_ctl -D "$pgdata" \
    -o "-c listen_addresses='' -c unix_socket_directories='$socket_dir' -c shared_memory_type=mmap -c dynamic_shared_memory_type=mmap -c fsync=off -c synchronous_commit=off -c full_page_writes=off" \
    -w start >/dev/null
server_started=1

psql_db() {
    rtk proxy psql -X -v ON_ERROR_STOP=1 -h "$socket_dir" -p 5432 -U "$db_user" -d postgres "$@"
}

psql_db_app() {
    local application_name="$1"
    shift
    PGAPPNAME="$application_name" psql_db "$@"
}

wait_for_activity() {
    local application_name="$1"
    local condition="$2"
    local attempt
    local matches
    for attempt in $(rtk seq 1 200); do
        matches="$(psql_db -Atc "SELECT count(*) FROM pg_stat_activity WHERE application_name = '$application_name' AND $condition")"
        if [[ "$matches" -gt 0 ]]; then
            return 0
        fi
        rtk sleep 0.05
    done
    rtk echo "Timed out waiting for PostgreSQL session $application_name ($condition)" >&2
    return 1
}

assert_query() {
    local expected="$1"
    local query="$2"
    local actual
    actual="$(psql_db -Atc "$query")"
    if [[ "$actual" != "$expected" ]]; then
        rtk echo "Expected [$expected], got [$actual] for query: $query" >&2
        return 1
    fi
}

psql_db <<'SQL'
CREATE SCHEMA auth;
CREATE TABLE auth.users (
    id uuid PRIMARY KEY,
    email text NOT NULL UNIQUE
);
CREATE TABLE public.assistants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug text NOT NULL UNIQUE,
    name text NOT NULL,
    created_by uuid,
    CONSTRAINT assistants_created_by_fkey
        FOREIGN KEY (created_by) REFERENCES auth.users(id) ON DELETE SET NULL
);
CREATE TABLE public.assistant_access (
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    assistant_id uuid NOT NULL REFERENCES public.assistants(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, assistant_id)
);
CREATE TABLE public.assistant_scope_metadata (
    assistant_id uuid PRIMARY KEY REFERENCES public.assistants(id) ON DELETE CASCADE
);
CREATE TABLE public.conversations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    assistant_id uuid REFERENCES public.assistants(id) ON DELETE SET NULL
);
INSERT INTO auth.users (id, email) VALUES
    ('a2000000-0000-4000-8000-000000000001', 'insert-first@example.invalid'),
    ('a2000000-0000-4000-8000-000000000002', 'delete-first@example.invalid'),
    ('a2000000-0000-4000-8000-000000000003', 'other-owner@example.invalid'),
    ('a2000000-0000-4000-8000-000000000004', 'conversation-owner@example.invalid');
INSERT INTO public.assistants (slug, name, created_by) VALUES
    ('race-curated-null-owner', 'Curated', NULL),
    ('race-other-owner', 'Other owner', 'a2000000-0000-4000-8000-000000000003');
INSERT INTO public.assistant_scope_metadata (assistant_id)
SELECT id FROM public.assistants WHERE slug = 'race-other-owner';
INSERT INTO public.assistant_access (user_id, assistant_id)
SELECT 'a2000000-0000-4000-8000-000000000004', id
FROM public.assistants WHERE slug = 'race-other-owner';
INSERT INTO public.conversations (user_id, assistant_id)
SELECT 'a2000000-0000-4000-8000-000000000004', id
FROM public.assistants WHERE slug = 'race-other-owner';
SQL

psql_db -f "$repo_root/supabase/migrations/20261205180000_account_erasure_assistant_race_guard.sql" >/dev/null

# Ordering A: child INSERT obtains the parent key-share lock first. The Auth
# DELETE waits, then cascades the committed assistant and both access grants.
psql_db_app assistant_insert_first >"$work_dir/insert-first.log" 2>&1 <<'SQL' &
BEGIN;
INSERT INTO public.assistants (slug, name, created_by)
VALUES ('race-insert-first', 'insert wins', 'a2000000-0000-4000-8000-000000000001');
INSERT INTO public.assistant_access (user_id, assistant_id)
SELECT 'a2000000-0000-4000-8000-000000000001', id
FROM public.assistants WHERE slug = 'race-other-owner';
INSERT INTO public.assistant_access (user_id, assistant_id)
SELECT 'a2000000-0000-4000-8000-000000000004', id
FROM public.assistants WHERE slug = 'race-insert-first';
SELECT pg_sleep(2);
COMMIT;
SQL
insert_pid=$!
wait_for_activity assistant_insert_first "wait_event = 'PgSleep'"
psql_db_app assistant_delete_blocked \
    -c "DELETE FROM auth.users WHERE id = 'a2000000-0000-4000-8000-000000000001'" \
    >"$work_dir/delete-blocked.log" 2>&1 &
blocked_delete_pid=$!
wait_for_activity assistant_delete_blocked "wait_event_type = 'Lock'"
wait "$insert_pid"
wait "$blocked_delete_pid"
assert_query 0 "SELECT count(*) FROM public.assistants WHERE slug = 'race-insert-first'"
assert_query 1 "SELECT count(*) FROM public.assistant_access"
assert_query 1 "SELECT count(*) FROM public.assistant_access acl JOIN public.assistants a ON a.id = acl.assistant_id WHERE a.slug = 'race-other-owner' AND acl.user_id = 'a2000000-0000-4000-8000-000000000004'"

# Ordering B: Auth DELETE locks the parent first and pauses in a test-only
# BEFORE DELETE trigger. The concurrent child INSERT blocks on FK validation,
# then fails after the parent deletion commits.
psql_db <<'SQL'
CREATE FUNCTION public.test_pause_auth_delete()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.id = 'a2000000-0000-4000-8000-000000000002' THEN
        PERFORM pg_sleep(1);
    END IF;
    RETURN OLD;
END;
$$;
CREATE TRIGGER test_pause_auth_delete
BEFORE DELETE ON auth.users
FOR EACH ROW EXECUTE FUNCTION public.test_pause_auth_delete();
SQL

PGAPPNAME=assistant_delete_first rtk proxy psql -X -v ON_ERROR_STOP=1 \
    -h "$socket_dir" -p 5432 -U "$db_user" -d postgres \
    -c "DELETE FROM auth.users WHERE id = 'a2000000-0000-4000-8000-000000000002'" \
    >"$work_dir/delete-first.log" 2>&1 &
delete_pid=$!
wait_for_activity assistant_delete_first "wait_event = 'PgSleep'"

PGAPPNAME=assistant_insert_blocked rtk proxy psql -X -v ON_ERROR_STOP=1 \
    -h "$socket_dir" -p 5432 -U "$db_user" -d postgres \
    -c "INSERT INTO public.assistants (slug, name, created_by) VALUES ('race-delete-first', 'delete wins', 'a2000000-0000-4000-8000-000000000002')" \
    >"$work_dir/insert-blocked.log" 2>&1 &
blocked_insert_pid=$!
wait_for_activity assistant_insert_blocked "wait_event_type = 'Lock'"
wait "$delete_pid"
if wait "$blocked_insert_pid"; then
    rtk echo 'The FK-blocked assistant INSERT unexpectedly succeeded' >&2
    exit 1
fi
rtk rg -q 'violates foreign key constraint' "$work_dir/insert-blocked.log"

assert_query 0 "SELECT count(*) FROM public.assistants WHERE slug IN ('race-insert-first', 'race-delete-first')"
assert_query 1 "SELECT count(*) FROM public.assistants WHERE slug = 'race-curated-null-owner' AND created_by IS NULL"
assert_query 1 "SELECT count(*) FROM public.assistants WHERE slug = 'race-other-owner' AND created_by = 'a2000000-0000-4000-8000-000000000003'"
assert_query 1 "SELECT count(*) FROM public.assistant_scope_metadata m JOIN public.assistants a ON a.id = m.assistant_id WHERE a.slug = 'race-other-owner'"
assert_query 1 "SELECT count(*) FROM public.conversations c JOIN auth.users u ON u.id = c.user_id WHERE u.id = 'a2000000-0000-4000-8000-000000000004' AND c.assistant_id = (SELECT id FROM public.assistants WHERE slug = 'race-other-owner')"
assert_query 0 "SELECT count(*) FROM auth.users WHERE id IN ('a2000000-0000-4000-8000-000000000001', 'a2000000-0000-4000-8000-000000000002')"

rtk echo 'PASS: both assistant erasure FK lock orderings; NULL-owner and other-user data preserved.'
