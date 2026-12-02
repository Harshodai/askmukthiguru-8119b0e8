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
    ('81818181-1111-4111-8111-111111111111'), ('81818181-2222-4222-8222-222222222222');
CREATE TABLE public.profiles (id uuid PRIMARY KEY REFERENCES auth.users(id));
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

-- Emulate Supabase defaults before applying the application's privilege migrations.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO service_role;

\i /migrations/20260506064449_d698be63-b027-463b-ba24-a90cec443811.sql
\i /migrations/20260825000000_restore_conversation_table_grants.sql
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
\i /migrations/20261028000001_corpus_gate_rejections.sql
\i /migrations/20261030000000_corpus_gate_rejections_verdict.sql
