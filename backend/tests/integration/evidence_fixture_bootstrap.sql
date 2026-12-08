-- Roles and minimal auth schema on the disposable PostgreSQL image.
CREATE ROLE anon;
CREATE ROLE authenticated;
CREATE ROLE service_role BYPASSRLS;
CREATE SCHEMA auth;
CREATE TABLE auth.users (id uuid PRIMARY KEY);
CREATE FUNCTION auth.jwt() RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('request.jwt.claims', true), '')::jsonb;
$$;
CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT (auth.jwt()->>'sub')::uuid;
$$;
GRANT USAGE ON SCHEMA auth TO authenticated, service_role;
INSERT INTO auth.users(id) VALUES
    ('81818181-1111-4111-8111-111111111111'), ('81818181-2222-4222-8222-222222222222'),
    ('81818181-3333-4333-8333-333333333333'), ('81818181-4444-4444-8444-444444444444');
CREATE TABLE public.profiles (id uuid PRIMARY KEY REFERENCES auth.users(id));
-- AuthPage calls ensure_profile_and_role for every signed-in account; mirror
-- that production account-presence invariant for these SQL-seeded users.
INSERT INTO public.profiles(id) SELECT id FROM auth.users ON CONFLICT DO NOTHING;
ALTER TABLE public.profiles ENABLE ROW LEVEL SECURITY;
GRANT SELECT ON public.profiles TO authenticated;
GRANT SELECT, INSERT, DELETE ON public.profiles TO service_role;
CREATE POLICY own_profile_select ON public.profiles
    FOR SELECT TO authenticated USING (id = auth.uid());
-- Legacy memory read shape used by the disposable seeker graph journey.
CREATE TABLE public.guru_memories (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid REFERENCES auth.users(id) ON DELETE CASCADE,
    tenant_id text, content text, source text, summary text, claim text,
    created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
    confidence double precision, decay_score double precision, fact_key text,
    valid_from timestamptz DEFAULT now(), valid_to timestamptz,
    metadata jsonb, source_conversation_id uuid
);
GRANT SELECT, DELETE ON public.guru_memories TO service_role;
-- The remaining legacy table shells are required by the consent policy migration.
CREATE TABLE public.guru_core_memory (user_id uuid, tenant_id text);
CREATE TABLE public.guru_session_summaries (user_id uuid, tenant_id text);
GRANT SELECT, DELETE ON public.guru_core_memory, public.guru_session_summaries TO service_role;

-- Emulate Supabase defaults before applying the application's privilege migrations.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO service_role;

\i /migrations/20260717191006_second_brain_vault.sql
\i /migrations/20260718120001_second_brain_keys_table.sql
\i /migrations/20260506064449_d698be63-b027-463b-ba24-a90cec443811.sql
\i /migrations/20260825000000_restore_conversation_table_grants.sql
\i /migrations/20260920120000_add_conversation_continuation_summary.sql
\i /migrations/20261107000000_create_message_citations.sql
\i /migrations/20261113000000_message_citations_owner_scoped_read.sql
INSERT INTO public.conversations(id, user_id, title) VALUES
    ('82828282-1111-4111-8111-111111111111', '81818181-1111-4111-8111-111111111111',
     'Historical unscoped fixture');
INSERT INTO public.chat_messages(conversation_id, role, content) VALUES
    ('82828282-1111-4111-8111-111111111111', 'user', 'Archived before tenant scoping');
\i /migrations/20260805000003_source_releases.sql
\i /migrations/20260805000004_source_release_rollback.sql
\i /migrations/20260814080000_harden_source_release_atomicity.sql
\i /migrations/20260616050717_7b7722a8-f581-4d55-bcae-7c4c45b30ab4.sql
\i /migrations/20260805000001_memory_outbox.sql
\i /migrations/20260911000000_create_canonical_memories.sql
\i /migrations/20260912000000_create_canonical_memory_events.sql
\i /migrations/20261021000000_memory_consent_receipt_provenance.sql
\i /migrations/20261021000050_memory_consent_history_and_outbox_binding.sql
\i /migrations/20261021000100_require_active_memory_consent.sql
\i /migrations/20261126000000_teaching_editorial_intelligence.sql
\i /migrations/20261126000100_seeker_comprehension_consent_binding.sql
\i /migrations/20261126120000_editorial_persistence.sql
\i /migrations/20261126130000_evidence_governance.sql
\i /migrations/20261126131000_evidence_graph_reviews.sql
\i /migrations/20261126132000_evidence_qdrant_projection.sql
\i /migrations/20261126133000_evidence_document_intake.sql
\i /migrations/20261126134000_evidence_okf_reviews.sql
-- A project from before scoping needs to survive the upgrade without implicit assignment.
INSERT INTO public.editorial_projects (id, title, topic)
VALUES ('00000000-0000-4000-8000-000000000003', 'Pre-scope fixture', 'fixture');
\i /migrations/20261126140000_editorial_atomic_commit.sql
\i /migrations/20261126150000_seeker_feedback.sql
\i /migrations/20261127020000_editorial_media.sql
\i /migrations/20261127030000_editorial_multi_clip_media.sql
\i /migrations/20261127040000_editorial_media_captions_retention.sql
\i /migrations/20261128000000_scope_conversation_history.sql
\i /migrations/20261128010000_timed_caption_batch_intake.sql
\i /migrations/20261205190000_sync_first_person_span_release_version.sql
\i /migrations/20261205200000_canonical_pdf_page_locators.sql
\i /migrations/20261205220000_pdf_source_registration.sql
\i /migrations/20261206000000_multi_guru_evidence_isolation.sql
\i /migrations/20261207013000_graph_projection_character_coordinates.sql
\i /migrations/20261207120000_pdf_orphan_deletion_fence.sql
\i /migrations/20261208070000_pdf_orphan_fence_v4.sql
\i /migrations/20261208080000_governance_audit_ledger.sql
\i /migrations/20261207160000_evidence_delivery_supersede.sql
\i /migrations/20261207180000_evidence_enqueue_successor_atomic.sql
\i /migrations/20261204030000_organization_membership_foundation.sql
\i /migrations/20261204040000_organization_discovery.sql
\i /migrations/20261204090000_research_collections.sql
\i /migrations/20261028000001_corpus_gate_rejections.sql
\i /migrations/20261030000000_corpus_gate_rejections_verdict.sql
\i /migrations/20261205170000_corpus_gate_rejection_source_coordinates.sql
-- Minimal disposable rows for the account-erasure HTTP journey. These shells
-- represent legacy memory tables that are not needed by the other fixtures.
DO $$
DECLARE table_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'user_episodes', 'memory_compaction_snapshots', 'user_scene_blocks',
        'user_skills', 'memory_audit_events', 'conversation_memories',
        'user_personas', 'pending_extractions'
    ] LOOP
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS public.%I '
            '(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid, tenant_id text, content text)',
            table_name
        );
    END LOOP;
END $$;

-- Keep the disposable export fixture aligned with the production profile
-- contract (supabase/schema_snapshot.sql). The earlier generic shell exposed
-- only id/user_id/tenant_id/content, so the real PostgREST export projection
-- failed at schema resolution instead of exercising tenant filtering.
CREATE TABLE IF NOT EXISTS public.user_profiles (
    id uuid DEFAULT gen_random_uuid(),
    user_id uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    tenant_id text NOT NULL DEFAULT 'oneness',
    preferred_language text DEFAULT 'en',
    spiritual_level text DEFAULT 'beginner',
    topics_of_interest text[] DEFAULT '{}',
    last_distress_assessment jsonb DEFAULT '{}',
    total_conversations integer DEFAULT 0,
    total_meditations_completed integer DEFAULT 0,
    favorite_teachings text[] DEFAULT '{}',
    codemix_preference boolean DEFAULT false,
    created_at double precision NOT NULL DEFAULT extract(epoch FROM now()),
    updated_at double precision NOT NULL DEFAULT extract(epoch FROM now())
);

ALTER TABLE public.user_profiles ENABLE ROW LEVEL SECURITY;
GRANT SELECT ON public.user_profiles TO authenticated;
CREATE POLICY own_user_profile_select ON public.user_profiles
    FOR SELECT TO authenticated USING (user_id = auth.uid());

CREATE TABLE IF NOT EXISTS public.study_notebooks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL, title text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS public.study_notebook_items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    notebook_id uuid NOT NULL REFERENCES public.study_notebooks(id) ON DELETE CASCADE,
    query text NOT NULL, answer text NOT NULL, citations jsonb DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT, INSERT, DELETE ON public.study_notebooks, public.study_notebook_items TO service_role;

-- Minimal owner-scoped activity tables for the browser restore policy fixture.
DO $$
DECLARE
    fixture_table text;
BEGIN
    FOREACH fixture_table IN ARRAY ARRAY['notes', 'meditation_sessions', 'user_course_progress']
    LOOP
        EXECUTE format('CREATE TABLE public.%I (id uuid PRIMARY KEY, user_id uuid NOT NULL)', fixture_table);
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', fixture_table);
        EXECUTE format('GRANT SELECT ON public.%I TO authenticated', fixture_table);
        EXECUTE format(
            'CREATE POLICY owner_read ON public.%I FOR SELECT TO authenticated USING (auth.uid() = user_id)',
            fixture_table
        );
    END LOOP;
END;
$$;
