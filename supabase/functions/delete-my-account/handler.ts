import { createClient, type SupabaseClient } from 'https://esm.sh/@supabase/supabase-js@2.45.0';
import { resolveAllowOrigin } from '../_shared/cors.ts';

export type DeleteTable =
  | 'seeker_comprehension_signals'
  | 'learning_path_progress'
  | 'whatsapp_account_links'
  | 'user_healing_progress'
  | 'notes'
  | 'pending_extractions'
  | 'feedback_events'
  | 'user_course_progress'
  | 'user_brain_edges'
  | 'user_brain_nodes'
  | 'user_brain_keys'
  | 'push_subscriptions'
  | 'push_devices'
  | 'chat_sessions'
  | 'chat_queries'
  // Per-user LLM usage metering; user_id is text with no FK, so nothing else erases it.
  | 'token_usage'
  | 'user_retention_cards'
  | 'user_streaks'
  | 'retention_events'
  | 'user_episodes'
  | 'user_personas'
  | 'user_scene_blocks'
  | 'user_skills'
  | 'canonical_memory_events'
  | 'canonical_memory_compaction_snapshots'
  | 'memory_audit_events'
  | 'memory_compaction_snapshots'
  | 'guru_core_memory'
  | 'guru_session_summaries'
  | 'memory_outbox'
  | 'memory_deletion_receipts'
  | 'memory_consent_receipts'
  | 'exit_surveys'
  | 'save_offers'
  | 'cancellations'
  | 'user_profiles'
  | 'conversation_memories'
  | 'canonical_memories'
  | 'guru_memories';

export const CASCADE_LEDGER_TABLES: ReadonlySet<DeleteTable> = new Set<DeleteTable>([
  'canonical_memory_events',
  'memory_audit_events',
  'memory_consent_receipts',
  'memory_deletion_receipts',
]);

export interface DeleteAccountDeps {
  createClient?: typeof createClient;
  fetch?: typeof fetch;
  backendUrl?: string;
  supabaseUrl?: string;
  supabaseAnonKey?: string;
  serviceRoleKey?: string;
  resolveAllowOrigin?: (req: Request) => string;
}

function readOptionalEnv(name: string): string {
  try {
    if (typeof Deno !== 'undefined' && Deno.permissions?.querySync) {
      const status = Deno.permissions.querySync({ name: 'env', variable: name });
      if (status.state !== 'granted') return '';
    }
    return Deno.env.get(name) ?? '';
  } catch {
    return '';
  }
}

function resolveCorsOrigin(
  req: Request,
  customResolver?: (req: Request) => string,
): string {
  if (customResolver) return customResolver(req);
  try {
    if (typeof Deno !== 'undefined' && Deno.permissions?.querySync) {
      const status = Deno.permissions.querySync({ name: 'env', variable: 'ALLOWED_ORIGINS' });
      if (status.state !== 'granted') return '*';
    }
    return resolveAllowOrigin(req);
  } catch {
    return '*';
  }
}

export async function deleteUserRows(
  admin: SupabaseClient,
  table: DeleteTable,
  userId: string,
): Promise<void> {
  const { error } = await admin.from(table).delete().eq('user_id', userId);
  if (!error) return;

  const errCode = String((error as { code?: unknown }).code ?? '');
  const errMsg = String(error.message ?? '');
  // On pre-migration schemas where service_role only holds SELECT/INSERT on
  // auth.users(id) ON DELETE CASCADE ledger tables, admin.auth.admin.deleteUser(userId)
  // removes these rows via PostgreSQL FK cascade once child cleanup succeeds.
  if (
    CASCADE_LEDGER_TABLES.has(table) &&
    (errCode === '42501' || /permission denied/i.test(errMsg))
  ) {
    console.warn(`[delete-my-account] Deferring cascade-owned ledger table ${table} to deleteUser()`);
    return;
  }

  throw new Error(`failed to delete ${table}: ${errMsg}`);
}

// The Postgres table list below is not the whole story: the FastAPI backend
// separately owns Qdrant vectors, Neo4j graph nodes, Redis ephemeral memory,
// and three guru_* Postgres tables (guru_core_memory, guru_memories,
// guru_session_summaries) that this function has no reach into. Purge those
// first, while the caller's bearer token is still valid — deleteUser() below
// invalidates it. (OH-P0-02, 2026-08-24)
//
// BACKEND_URL is required. Account deletion must not proceed while any
// external memory plane could retain the user's data.
export async function purgeBackendMemory(
  authHeader: string,
  backendUrl?: string,
  fetchFn: typeof fetch = fetch,
): Promise<void> {
  const resolvedUrl = backendUrl !== undefined ? backendUrl : readOptionalEnv('BACKEND_URL');
  if (!resolvedUrl) {
    throw new Error('BACKEND_URL is required; refusing account deletion without confirmed memory erasure');
  }
  const res = await fetchFn(`${resolvedUrl.replace(/\/$/, '')}/api/account/purge-memory`, {
    method: 'DELETE',
    headers: { Authorization: authHeader },
  });
  if (!res.ok) {
    throw new Error(`backend memory purge failed: ${res.status} ${await res.text()}`);
  }
  const result = await res.json().catch(() => null);
  if (!result || result.status !== 'ok' || result.restore_protection !== 'confirmed') {
    throw new Error('backend memory purge did not confirm complete erasure');
  }
}

export async function deleteConversations(
  admin: SupabaseClient,
  userId: string,
): Promise<void> {
  const { data: conversations, error: conversationLookupError } = await admin
    .from('conversations')
    .select('id')
    .eq('user_id', userId);
  if (conversationLookupError) {
    throw new Error(`failed to list conversations: ${conversationLookupError.message}`);
  }

  const conversationIds = (conversations ?? []).map((conversation) => conversation.id);
  for (let i = 0; i < conversationIds.length; i += 200) {
    const batch = conversationIds.slice(i, i + 200);
    const { error: messageError } = await admin
      .from('chat_messages')
      .delete()
      .in('conversation_id', batch);
    if (messageError) throw new Error(`failed to delete chat_messages: ${messageError.message}`);
  }

  const { error: conversationError } = await admin
    .from('conversations')
    .delete()
    .eq('user_id', userId);
  if (conversationError) throw new Error(`failed to delete conversations: ${conversationError.message}`);
}

export async function deleteStudyNotebooks(
  admin: SupabaseClient,
  userId: string,
): Promise<void> {
  const { data: notebooks, error: notebookLookupError } = await admin
    .from('study_notebooks')
    .select('id')
    .eq('user_id', userId);
  if (notebookLookupError) {
    throw new Error(`failed to list study_notebooks: ${notebookLookupError.message}`);
  }

  const notebookIds = (notebooks ?? []).map((notebook) => notebook.id);
  for (let i = 0; i < notebookIds.length; i += 200) {
    const batch = notebookIds.slice(i, i + 200);
    const { error: itemError } = await admin
      .from('study_notebook_items')
      .delete()
      .in('notebook_id', batch);
    if (itemError) throw new Error(`failed to delete study_notebook_items: ${itemError.message}`);
  }

  const { error: notebookError } = await admin
    .from('study_notebooks')
    .delete()
    .eq('user_id', userId);
  if (notebookError) throw new Error(`failed to delete study_notebooks: ${notebookError.message}`);
}

/** Remove the user's grants and owned assistant content before Auth deletion.
 * The ownership FK also cascades during hard deletion to catch concurrent inserts.
 */
export async function deleteOwnedAssistants(
  admin: SupabaseClient,
  userId: string,
): Promise<void> {
  const { error: accessError } = await admin
    .from('assistant_access')
    .delete()
    .eq('user_id', userId);
  if (accessError) {
    throw new Error(`failed to delete assistant_access: ${accessError.message}`);
  }

  const { error: assistantsError } = await admin
    .from('assistants')
    .delete()
    .eq('created_by', userId);
  if (assistantsError) {
    throw new Error(`failed to delete assistants: ${assistantsError.message}`);
  }
}

export async function deleteOwnedFollowups(
  admin: SupabaseClient,
  userId: string,
): Promise<void> {
  const { error } = await admin
    .from('facilitator_followups')
    .delete()
    .eq('created_by', userId);
  if (!error) return;

  const errCode = String((error as { code?: unknown }).code ?? '');
  const errMsg = String(error.message ?? '');
  if (
    errCode === '42P01' ||
    errCode === 'PGRST205' ||
    /could not find the table/i.test(errMsg)
  ) {
    return;
  }
  throw new Error(`failed to delete facilitator_followups: ${errMsg}`);
}

export async function deleteMyAccount(
  req: Request,
  maybeDeps?: DeleteAccountDeps,
): Promise<Response> {
  const deps =
    maybeDeps && typeof maybeDeps === 'object' && !('remoteAddr' in maybeDeps)
      ? maybeDeps
      : undefined;
  const clientFactory = deps?.createClient ?? createClient;
  const fetchFn = deps?.fetch ?? fetch;

  const corsHeaders = {
    'Access-Control-Allow-Origin': resolveCorsOrigin(req, deps?.resolveAllowOrigin),
    'Access-Control-Allow-Headers': 'authorization, x-client-info, apikey, content-type',
    'Access-Control-Allow-Methods': 'POST, OPTIONS',
  };
  if (req.method === 'OPTIONS') return new Response('ok', { headers: corsHeaders });

  try {
    const authHeader = req.headers.get('Authorization');
    if (!authHeader) {
      return new Response(JSON.stringify({ error: 'Missing Authorization header' }), {
        status: 401,
        headers: { ...corsHeaders, 'Content-Type': 'application/json' },
      });
    }

    const supabaseUrl = deps?.supabaseUrl !== undefined ? deps.supabaseUrl : readOptionalEnv('SUPABASE_URL');
    const supabaseAnonKey = deps?.supabaseAnonKey !== undefined
      ? deps.supabaseAnonKey
      : readOptionalEnv('SUPABASE_ANON_KEY');
    const serviceRoleKey = deps?.serviceRoleKey !== undefined
      ? deps.serviceRoleKey
      : readOptionalEnv('SUPABASE_SERVICE_ROLE_KEY');
    if (!supabaseUrl || !supabaseAnonKey || !serviceRoleKey) {
      return new Response(JSON.stringify({ error: 'Server configuration error' }), {
        status: 500,
        headers: { ...corsHeaders, 'Content-Type': 'application/json' },
      });
    }

    const userClient = clientFactory(
      supabaseUrl,
      supabaseAnonKey,
      { global: { headers: { Authorization: authHeader } } },
    );

    const { data: userRes, error: userErr } = await userClient.auth.getUser();
    if (userErr || !userRes.user) {
      return new Response(JSON.stringify({ error: 'Invalid session' }), {
        status: 401,
        headers: { ...corsHeaders, 'Content-Type': 'application/json' },
      });
    }
    const userId = userRes.user.id;

    const admin = clientFactory(
      supabaseUrl,
      serviceRoleKey,
      { auth: { persistSession: false } },
    );

    // Delete child/telemetry rows before Auth deletion. Every operation is checked;
    // a partial purge must never be reported as a successful account deletion.
    await purgeBackendMemory(authHeader, deps?.backendUrl, fetchFn);
    await deleteConversations(admin, userId);
    await deleteStudyNotebooks(admin, userId);
    await deleteOwnedAssistants(admin, userId);
    await deleteOwnedFollowups(admin, userId);
    for (const table of [
      'seeker_comprehension_signals',
      'learning_path_progress',
      'whatsapp_account_links',
      'user_healing_progress',
      'notes',
      'pending_extractions',
      'feedback_events',
      'user_course_progress',
      'user_brain_edges',
      'user_brain_nodes',
      'user_brain_keys',
      'push_subscriptions',
      'push_devices',
      'chat_sessions',
      'chat_queries',
      'token_usage',
      'user_retention_cards',
      'user_streaks',
      'retention_events',
      'user_episodes',
      'user_personas',
      'user_scene_blocks',
      'user_skills',
      'canonical_memory_events',
      'canonical_memory_compaction_snapshots',
      'memory_audit_events',
      'memory_compaction_snapshots',
      'guru_core_memory',
      'guru_session_summaries',
      'memory_outbox',
      'memory_consent_receipts',
      'exit_surveys',
      'save_offers',
      'cancellations',
      'user_profiles',
      'conversation_memories',
      'canonical_memories',
      'guru_memories',
      'memory_deletion_receipts',
    ] as DeleteTable[]) {
      await deleteUserRows(admin, table, userId);
    }

    const { error: meditationError } = await admin
      .from('meditation_sessions')
      .delete()
      .eq('user_id', userId);
    if (meditationError) throw new Error(`failed to delete meditation_sessions: ${meditationError.message}`);

    const { error: rolesError } = await admin.from('user_roles').delete().eq('user_id', userId);
    if (rolesError) throw new Error(`failed to delete user_roles: ${rolesError.message}`);

    const { error: profileError } = await admin.from('profiles').delete().eq('id', userId);
    if (profileError) throw new Error(`failed to delete profiles: ${profileError.message}`);

    const { error: delErr } = await admin.auth.admin.deleteUser(userId, false);
    if (delErr) throw delErr;

    return new Response(
      JSON.stringify({ ok: true }),
      { headers: { ...corsHeaders, 'Content-Type': 'application/json' } },
    );
  } catch (e) {
    console.error('[delete-my-account]', e);
    return new Response(
      JSON.stringify({ error: 'Account deletion did not complete. Please contact support.' }),
      { status: 500, headers: { ...corsHeaders, 'Content-Type': 'application/json' } },
    );
  }
}
