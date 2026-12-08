-- PR #133 owner-scoped export snapshot RPC — DRAFT ONLY
--
-- This file is intentionally outside supabase/migrations. Do not apply it until:
--   1. the Edge handler consumes this RPC instead of independent PostgREST reads;
--   2. every section's projection is reviewed against the live schema;
--   3. disposable PostgreSQL tests prove owner isolation and mutation/erasure races;
--   4. hosted migration/version evidence is collected.
--
-- Design rule: one RPC invocation is one SQL statement from the Edge client's
-- perspective. All section reads below share PostgreSQL's statement snapshot.
-- A timestamp or txid returned alongside independent reads would NOT satisfy this.

begin;

create or replace function public.export_owner_account_snapshot(p_user_id uuid)
returns jsonb
language plpgsql
security definer
stable
set search_path = ''
as $$
declare
  sections jsonb := '{}'::jsonb;
  section_counts jsonb;
  rows_json jsonb;
  table_name text;
  caller_role text := coalesce(current_setting('request.jwt.claim.role', true), '');
begin
  -- Authenticated callers can export only themselves. The Edge function uses
  -- the protected service_role key and supplies the verified Auth user id.
  if p_user_id is null
     or (auth.uid() is distinct from p_user_id and caller_role <> 'service_role') then
    raise exception using
      errcode = '42501',
      message = 'export snapshot is not authorized for this user';
  end if;

  -- Simple owner-scoped relations. The allowlist is deliberate: do not turn
  -- this into a caller-selected table/column query.
  foreach table_name in array array[
    'user_profiles',
    'conversations',
    'meditation_sessions',
    'canonical_memories',
    'guru_memories',
    'memory_consent_receipts',
    'seeker_comprehension_signals',
    'learning_path_progress',
    'study_notebooks',
    'user_episodes',
    'notes',
    'guru_session_summaries',
    'chat_sessions',
    'user_healing_progress',
    'user_course_progress',
    'user_streaks',
    'user_retention_cards',
    'retention_events',
    'exit_surveys',
    'save_offers',
    'cancellations',
    'guru_core_memory',
    'conversation_memories',
    'user_personas',
    'user_scene_blocks',
    'user_skills',
    'canonical_memory_events',
    'memory_audit_events',
    'canonical_memory_compaction_snapshots',
    'memory_compaction_snapshots'
  ] loop
    execute format(
      'select coalesce(jsonb_agg(to_jsonb(r)), ''[]''::jsonb)
         from public.%I as r
        where r.user_id = $1',
      table_name
    ) into rows_json using p_user_id;
    sections := jsonb_set(sections, array[table_name], coalesce(rows_json, '[]'::jsonb), true);
  end loop;

  -- Profile identity uses profiles.id rather than profiles.user_id.
  select coalesce(jsonb_agg(to_jsonb(r)), '[]'::jsonb)
    into rows_json
    from public.profiles as r
   where r.id = p_user_id;
  sections := jsonb_set(sections, array['profiles'], rows_json, true);

  -- User roles are returned as the public export shape, not as unrelated
  -- administrator metadata.
  select coalesce(jsonb_agg(jsonb_build_object('role', r.role) order by r.role), '[]'::jsonb)
    into rows_json
    from public.user_roles as r
   where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['roles'], rows_json, true);

  -- Chat messages are owned through the user's conversations.
  select coalesce(jsonb_agg(to_jsonb(r)), '[]'::jsonb)
    into rows_json
    from public.chat_messages as r
   where exists (
     select 1 from public.conversations as c
      where c.id = r.conversation_id
        and c.user_id = p_user_id
   );
  sections := jsonb_set(sections, array['chat_messages'], rows_json, true);

  -- Notebook items are owned through the user's notebooks.
  select coalesce(jsonb_agg(to_jsonb(r)), '[]'::jsonb)
    into rows_json
    from public.study_notebook_items as r
   where exists (
     select 1 from public.study_notebooks as n
      where n.id = r.notebook_id
        and n.user_id = p_user_id
   );
  sections := jsonb_set(sections, array['study_notebook_items'], rows_json, true);

  -- chat_queries and chat_responses use explicit public projections. Never
  -- return evaluator scores, confidence, flags, or judge reasoning.
  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id,
    'user_id', r.user_id,
    'query_text', r.query_text,
    'created_at', r.created_at
  )), '[]'::jsonb)
    into rows_json
    from public.chat_queries as r
   where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['chat_queries'], rows_json, true);

  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id,
    'query_id', r.query_id,
    'response_text', r.response_text,
    'citations', r.citations,
    'created_at', r.created_at
  )), '[]'::jsonb)
    into rows_json
    from public.chat_responses as r
   where exists (
     select 1 from public.chat_queries as q
      where q.id = r.query_id
        and q.user_id = p_user_id
   );
  sections := jsonb_set(sections, array['chat_responses'], rows_json, true);

  -- Queue exports are projected to the same user-facing fields as the Edge
  -- handler. Internal payload keys and worker state never leave this function.
  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id,
    'user_id', r.user_id,
    'tenant_id', r.tenant_id,
    'session_id', r.session_id,
    'created_at', r.created_at,
    'user_message', case when jsonb_typeof(r.payload) = 'object' then r.payload ->> 'user_message' else null end,
    'assistant_answer', case when jsonb_typeof(r.payload) = 'object' then r.payload ->> 'assistant_answer' else null end
  )), '[]'::jsonb)
    into rows_json
    from public.memory_outbox as r
   where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['memory_outbox'], rows_json, true);

  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id,
    'user_id', r.user_id,
    'tenant_id', r.tenant_id,
    'created_at', r.created_at,
    'user_message', case when jsonb_typeof(r.payload) = 'object' then r.payload ->> 'user_message' else null end,
    'assistant_message', case when jsonb_typeof(r.payload) = 'object' then r.payload ->> 'assistant_message' else null end,
    'conversation_id', case when jsonb_typeof(r.payload) = 'object' then r.payload ->> 'conversation_id' else null end
  )), '[]'::jsonb)
    into rows_json
    from public.pending_extractions as r
   where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['pending_extractions'], rows_json, true);

  -- Sensitive relations use explicit projections matching the existing export
  -- contract rather than exposing arbitrary table columns.
  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id, 'user_id', r.user_id, 'query_id', r.query_id,
    'rating', r.rating, 'comment', r.comment, 'query_text', r.query_text,
    'answer_text', r.answer_text, 'feedback_text', r.feedback_text,
    'created_at', r.created_at
  )), '[]'::jsonb)
    into rows_json from public.feedback_events as r where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['feedback_events'], rows_json, true);

  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id, 'user_id', r.user_id, 'tenant_id', r.tenant_id,
    'phone_number_masked', r.phone_number_masked, 'status', r.status,
    'sync_history_consent', r.sync_history_consent,
    'memory_write_consent', r.memory_write_consent,
    'linked_at', r.linked_at, 'revoked_at', r.revoked_at,
    'created_at', r.created_at, 'updated_at', r.updated_at
  )), '[]'::jsonb)
    into rows_json from public.whatsapp_account_links as r where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['whatsapp_account_links'], rows_json, true);

  select coalesce(jsonb_agg(jsonb_build_object(
    'user_id', r.user_id, 'assistant_id', r.assistant_id,
    'granted_via', r.granted_via, 'created_at', r.created_at
  )), '[]'::jsonb)
    into rows_json from public.assistant_access as r where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['assistant_access'], rows_json, true);

  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id, 'created_by', r.created_by, 'name', r.name,
    'description', r.description, 'avatar_url', r.avatar_url,
    'system_prompt', r.system_prompt, 'starter_questions', r.starter_questions,
    'knowledge_tags', r.knowledge_tags, 'visibility', r.visibility,
    'created_at', r.created_at, 'updated_at', r.updated_at
  )), '[]'::jsonb)
    into rows_json from public.assistants as r where r.created_by = p_user_id;
  sections := jsonb_set(sections, array['assistants'], rows_json, true);

  select coalesce(jsonb_agg(jsonb_build_object(
    'id', r.id, 'user_id', r.user_id, 'deleted_at', r.deleted_at, 'status', r.status
  )), '[]'::jsonb)
    into rows_json from public.memory_deletion_receipts as r where r.user_id = p_user_id;
  sections := jsonb_set(sections, array['memory_deletion_receipts'], rows_json, true);

  select coalesce(jsonb_object_agg(e.key, case
    when jsonb_typeof(e.value) = 'array' then jsonb_array_length(e.value)
    else 1
  end), '{}'::jsonb)
    into section_counts
    from jsonb_each(sections) as e(key, value);

  return jsonb_build_object(
    'snapshot_id', txid_current_snapshot()::text,
    'snapshot_consistent', true,
    'sections', sections,
    'section_counts', section_counts
  );
end;
$$;

comment on function public.export_owner_account_snapshot(uuid) is
  'Owner-scoped single-statement export snapshot. Draft for PR #133; wire the Edge handler before enabling.';

revoke all on function public.export_owner_account_snapshot(uuid) from public, anon;
grant execute on function public.export_owner_account_snapshot(uuid) to authenticated, service_role;

commit;

-- Required follow-up before this becomes an applied migration:
-- * Add an Edge client path that calls this RPC and maps every returned section.
-- * Keep the final erasure-fence check after the RPC and vault export.
-- * Add disposable SQL tests for auth isolation, mid-export mutation, and
--   account-erasure races.
-- * Verify all explicit column names/types against the hosted schema.
-- * Only then change snapshot_consistent/export_complete semantics.
