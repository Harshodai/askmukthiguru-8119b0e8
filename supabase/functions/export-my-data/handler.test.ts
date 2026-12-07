import type { createClient } from 'https://esm.sh/@supabase/supabase-js@2.45.0';
import { exportMyData } from './handler.ts';

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

function assertEquals<T>(actual: T, expected: T, message: string): void {
  const actualJson = JSON.stringify(actual);
  const expectedJson = JSON.stringify(expected);
  if (actualJson !== expectedJson) {
    throw new Error(`${message}: expected ${expectedJson}, got ${actualJson}`);
  }
}

interface TableError {
  code?: string;
  message: string;
}

interface FakeExportStore {
  userId?: string;
  email?: string;
  getUserError?: { message: string } | null;
  profile?: Record<string, unknown> | null;
  roles?: Array<Record<string, unknown>>;
  tables?: Record<string, Array<Record<string, unknown>>>;
  studyNotebookItemsByNotebookId?: Record<string, Array<Record<string, unknown>>>;
  anonErrors?: Record<string, TableError>;
  serviceErrors?: Record<string, TableError>;
  fenceState?: string | null;
  fenceStates?: Array<string | null>;
}

function makeFakeCreateClient(store: FakeExportStore) {
  const notebookItemQueries: Array<{ batch: string[]; start: number; end: number }> = [];
  const clientCreations: Array<{ url: string; key: string }> = [];
  const serviceQueriedTables: string[] = [];
  const anonQueriedTables: string[] = [];
  const queryFilters: Array<{
    table: string;
    filters: Array<[string, unknown]>;
    inFilters: Array<[string, string[]]>;
    selectedColumns: string;
    orderBy: string[];
    ranges: Array<[number, number]>;
  }> = [];
  let fenceReads = 0;
  const nextFenceState = () => store.fenceStates?.[fenceReads++] ?? store.fenceState ?? 'clear';

  const makeClient = (isServiceRole: boolean) => ({
    auth: {
      getUser() {
        if (store.getUserError) {
          return Promise.resolve({ data: { user: null }, error: store.getUserError });
        }
        return Promise.resolve({
          data: {
            user: store.userId
              ? { id: store.userId, email: store.email ?? 'seeker@example.test' }
              : null,
          },
          error: null,
        });
      },
    },
    rpc(fnName: string) {
      if (isServiceRole) serviceQueriedTables.push(`rpc:${fnName}`);
      else anonQueriedTables.push(`rpc:${fnName}`);
      if (fnName === 'personal_data_serving_allowed') {
        const err = store.anonErrors?.[fnName];
        return Promise.resolve({ data: err ? null : nextFenceState() === 'clear', error: err ?? null });
      }
      return {
        order(_col: string) {
          return this;
        },
        range(start: number, end: number) {
          const err = isServiceRole ? store.serviceErrors?.[fnName] : store.anonErrors?.[fnName];
          if (err) return Promise.resolve({ data: null, error: err });
          const rows = store.roles ?? [];
          return Promise.resolve({ data: rows.slice(start, end + 1), error: null });
        },
      };
    },
    from(table: string) {
      if (isServiceRole) serviceQueriedTables.push(table);
      else anonQueriedTables.push(table);

      let inBatch: string[] | null = null;
      let inColumn: string | null = null;
      let selectedColumns = '*';
      const filters: Array<[string, unknown]> = [];
      const query = { table, filters, inFilters: [] as Array<[string, string[]]>, selectedColumns, orderBy: [] as string[], ranges: [] as Array<[number, number]> };
      queryFilters.push(query);
      return {
        select(cols: string) {
          selectedColumns = cols;
          query.selectedColumns = cols;
          return this;
        },
        eq(col: string, val: unknown) {
          filters.push([col, val]);
          return this;
        },
        in(col: string, vals: string[]) {
          query.inFilters.push([col, [...vals]]);
          if ((table === 'study_notebook_items' && col === 'notebook_id') || (table === 'chat_responses' && col === 'query_id')) {
            inBatch = vals;
            inColumn = col;
          }
          return this;
        },
        order(col: string) {
          query.orderBy.push(col);
          return this;
        },
        maybeSingle() {
          const err = isServiceRole ? store.serviceErrors?.[table] : store.anonErrors?.[table];
          if (err) return Promise.resolve({ data: null, error: err });
          if (table === 'restore_serving_fence') {
            const state = store.fenceState === null ? null : nextFenceState();
            return Promise.resolve({ data: state === null ? null : { state }, error: null });
          }
          return Promise.resolve({ data: store.profile ?? null, error: null });
        },
        range(start: number, end: number) {
          query.ranges.push([start, end]);
          if (table === 'study_notebook_items' && inBatch !== null) {
            notebookItemQueries.push({ batch: [...inBatch], start, end });
          }
          const err = isServiceRole ? store.serviceErrors?.[table] : store.anonErrors?.[table];
          if (err) return Promise.resolve({ data: null, error: err });

          let rows: Array<Record<string, unknown>> = [];
          if (table === 'study_notebook_items' && inBatch !== null) {
            const byNotebook = store.studyNotebookItemsByNotebookId ?? {};
            for (const nbId of inBatch) {
              rows.push(...(byNotebook[nbId] ?? []));
            }
          } else {
            rows = store.tables?.[table] ?? [];
          }
          rows = rows.filter((row) => filters.every(([col, val]) => row[col] === val));
          if (inBatch !== null && inColumn !== null) {
            rows = rows.filter((row) => inBatch!.includes(String(row[inColumn!] ?? '')));
          }
          if (selectedColumns !== '*') {
            const columns = selectedColumns.split(',').map((col) => col.trim());
            rows = rows.map((row) => Object.fromEntries(columns.filter((col) => col in row).map((col) => [col, row[col]])));
          }
          return Promise.resolve({
            data: rows.slice(start, end + 1),
            error: null,
          });
        },
      };
    },
  });

  const createClientFn = ((url: string, key: string) => {
    clientCreations.push({ url, key });
    const isServiceRole = key === 'test-service-role-key';
    return makeClient(isServiceRole);
  }) as unknown as typeof createClient;

  return {
    createClient: createClientFn,
    notebookItemQueries,
    clientCreations,
    serviceQueriedTables,
    anonQueriedTables,
    queryFilters,
  };
}

Deno.test('exportMyData handles OPTIONS and 405 with Cache-Control: private, no-store', async () => {
  const optionsRes = await exportMyData(
    new Request('https://edge.test/export-my-data', { method: 'OPTIONS' }),
  );
  assertEquals(optionsRes.status, 200, 'OPTIONS status');
  assertEquals(await optionsRes.text(), 'ok', 'OPTIONS body');
  assertEquals(
    optionsRes.headers.get('Cache-Control'),
    'private, no-store',
    'OPTIONS Cache-Control',
  );

  for (const method of ['PUT', 'DELETE', 'PATCH']) {
    const res = await exportMyData(
      new Request('https://edge.test/export-my-data', { method }),
    );
    assertEquals(res.status, 405, `${method} must return 405`);
    assertEquals(res.headers.get('Allow'), 'GET, POST, OPTIONS', 'Allow header on 405');
    assertEquals(
      res.headers.get('Cache-Control'),
      'private, no-store',
      '405 Cache-Control',
    );
  }
});

Deno.test('exportMyData returns 401 for missing header or invalid session with no-store', async () => {
  const missingAuthRes = await exportMyData(
    new Request('https://edge.test/export-my-data', { method: 'GET' }),
  );
  assertEquals(missingAuthRes.status, 401, 'Missing Authorization status');
  assertEquals(
    missingAuthRes.headers.get('Cache-Control'),
    'private, no-store',
    '401 Cache-Control',
  );
  assertEquals(
    await missingAuthRes.json(),
    { error: 'Missing Authorization header' },
    'Missing auth message',
  );

  const fake = makeFakeCreateClient({ getUserError: { message: 'expired' } });
  const badSessionRes = await exportMyData(
    new Request('https://edge.test/export-my-data', {
      method: 'POST',
      headers: { Authorization: 'Bearer expired' },
    }),
    {
      createClient: fake.createClient,
      serviceRoleKey: '',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
    },
  );
  assertEquals(badSessionRes.status, 401, 'Invalid session status');
  assertEquals(
    badSessionRes.headers.get('Cache-Control'),
    'private, no-store',
    'Invalid session Cache-Control',
  );
  assertEquals(await badSessionRes.json(), { error: 'Invalid session' }, 'Invalid session body');
});

Deno.test('exportMyData fails closed when the fence cannot be verified', async () => {
  for (const scenario of [
    { serviceRoleKey: '', store: { userId: 'user', fenceState: 'fenced' } },
    { serviceRoleKey: 'test-service-role-key', store: { userId: 'user', fenceState: 'fenced' } },
    { serviceRoleKey: 'test-service-role-key', store: { userId: 'user', fenceState: null } },
    { serviceRoleKey: 'test-service-role-key', store: { userId: 'user', fenceState: 'unknown' } },
    { serviceRoleKey: 'test-service-role-key', store: { userId: 'user', serviceErrors: { restore_serving_fence: { message: 'unreadable' } } } },
  ]) {
    const fake = makeFakeCreateClient(scenario.store);
    const res = await exportMyData(new Request('https://edge.test/export-my-data', {
      method: 'GET', headers: { Authorization: 'Bearer valid-jwt' },
    }), { createClient: fake.createClient, serviceRoleKey: scenario.serviceRoleKey,
      supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key' });
    assertEquals(res.status, 503, 'Fence must deny export');
    assertEquals(res.headers.get('Cache-Control'), 'private, no-store', '503 Cache-Control');
    assertEquals(fake.anonQueriedTables, scenario.serviceRoleKey ? [] : ['rpc:personal_data_serving_allowed'], 'No personal reads under the user client');
    assert(fake.serviceQueriedTables.every((table) => table === 'restore_serving_fence'), 'No privileged personal reads');
  }
});

Deno.test('exportMyData discards collected data when the fence closes during export', async () => {
  const fake = makeFakeCreateClient({ userId: 'user', fenceStates: ['clear', 'fenced'] });
  const res = await exportMyData(new Request('https://edge.test/export-my-data', {
    headers: { Authorization: 'Bearer valid-jwt' },
  }), {
    createClient: fake.createClient, serviceRoleKey: '',
    supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key',
  });
  assertEquals(res.status, 503, 'Fence must deny the completed export');
  assertEquals(res.headers.get('Cache-Control'), 'private, no-store', '503 Cache-Control');
});

Deno.test('exportMyData populates all service-role sections and chunks >200 notebooks when serviceRoleKey is supplied', async () => {
  const notebooks = Array.from({ length: 205 }, (_, i) => ({
    id: `nb-${String(i).padStart(3, '0')}`,
    user_id: 'seeker-99',
    title: `Notebook ${i}`,
  }));
  const itemsByNotebook: Record<string, Array<Record<string, unknown>>> = {
    'nb-000': [{ id: 'item-0', notebook_id: 'nb-000', title: 'First note' }],
    'nb-200': [{ id: 'item-200', notebook_id: 'nb-200', title: 'Chunk 2 note' }],
    'nb-204': [{ id: 'item-204', notebook_id: 'nb-204', title: 'Final chunk note' }],
  };

  const fake = makeFakeCreateClient({
    userId: 'seeker-99',
    email: 'seeker99@example.test',
    profile: { id: 'seeker-99', full_name: 'Seeker 99' },
    roles: [{ role: 'seeker' }],
    tables: {
      user_profiles: [{ user_id: 'seeker-99', preferred_language: 'en' }],
      conversations: [{ id: 'conv-1', user_id: 'seeker-99' }],
      chat_messages: [{ id: 'msg-1', conversation_id: 'conv-1', content: 'Stillness' }],
      canonical_memories: [{ id: 'cm-1', user_id: 'seeker-99', tenant_id: 'default', statement: 'Practice morning breath' }],
      guru_memories: [{ id: 'gm-1', user_id: 'seeker-99', content: 'Quiet mind' }],
      meditation_sessions: [{ id: 'ms-1', user_id: 'seeker-99', duration_seconds: 600 }],
      memory_consent_receipts: [{ id: 'mcr-1', user_id: 'seeker-99', tenant_id: 'default', granted: true }],
      seeker_comprehension_signals: [{ id: 'scs-1', user_id: 'seeker-99', tenant_id: 'default', signal_type: 'needs_example' }],
      learning_path_progress: [{ id: 'lpp-1', user_id: 'seeker-99', tenant_id: 'default', step: 'intro' }],
      study_notebooks: notebooks,
      user_episodes: [{ id: 'ep-1', user_id: 'seeker-99', query: 'What is stillness?' }],
    },
    studyNotebookItemsByNotebookId: itemsByNotebook,
  });

  const res = await exportMyData(
    new Request('https://edge.test/export-my-data', {
      method: 'GET',
      headers: { Authorization: 'Bearer valid-jwt' },
    }),
    {
      createClient: fake.createClient,
      serviceRoleKey: 'test-service-role-key',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
    },
  );

  assertEquals(res.status, 200, 'Populated export status');
  assertEquals(res.headers.get('Cache-Control'), 'private, no-store', '200 Cache-Control');
  assertEquals(
    res.headers.get('Content-Disposition'),
    'attachment; filename="askmukthiguru-export-seeker-99.json"',
    'Content-Disposition header',
  );

  const payload = await res.json();
  assertEquals(payload.user, { id: 'seeker-99', email: 'seeker99@example.test' }, 'User info');
  assertEquals(payload.profile, { id: 'seeker-99', full_name: 'Seeker 99' }, 'Profile');
  assertEquals(
    payload.user_profiles,
    [{ user_id: 'seeker-99', preferred_language: 'en' }],
    'user_profiles populated',
  );
  assertEquals(
    payload.memory_consent_receipts,
    [{ id: 'mcr-1', user_id: 'seeker-99', tenant_id: 'default', granted: true }],
    'memory_consent_receipts populated',
  );
  assertEquals(
    payload.seeker_comprehension_signals,
    [{ id: 'scs-1', user_id: 'seeker-99', tenant_id: 'default', signal_type: 'needs_example' }],
    'seeker_comprehension_signals populated',
  );
  assertEquals(
    payload.learning_path_progress,
    [{ id: 'lpp-1', user_id: 'seeker-99', tenant_id: 'default', step: 'intro' }],
    'learning_path_progress populated',
  );
  assertEquals(
    payload.user_episodes,
    [{ id: 'ep-1', user_id: 'seeker-99', query: 'What is stillness?' }],
    'user_episodes populated',
  );
  assertEquals(payload.study_notebooks.length, 205, 'All 205 study_notebooks exported');
  assertEquals(
    payload.study_notebook_items,
    [
      { id: 'item-0', notebook_id: 'nb-000', title: 'First note' },
      { id: 'item-200', notebook_id: 'nb-200', title: 'Chunk 2 note' },
      { id: 'item-204', notebook_id: 'nb-204', title: 'Final chunk note' },
    ],
    'study_notebook_items collected across >200 notebook batches',
  );
  assertEquals(
    fake.notebookItemQueries.filter((q) => q.start === 0).map((q) => q.batch.length),
    [200, 5],
    'study_notebook_items must query in chunks of 200',
  );
  assertEquals(
    fake.notebookItemQueries.length,
    4,
    'each chunk paginates until an empty page terminates readExportPages',
  );
  assert(
    !('omitted_service_role_sections' in payload),
    'omitted_service_role_sections must not appear when serviceRoleKey is supplied and all reads succeed',
  );

  for (const serviceTable of [
    'memory_consent_receipts',
    'seeker_comprehension_signals',
    'learning_path_progress',
    'study_notebooks',
    'study_notebook_items',
    'user_episodes',
  ]) {
    assert(
      fake.serviceQueriedTables.includes(serviceTable),
      `${serviceTable} must be queried via serviceRoleKey client`,
    );
  }
  assert(
    fake.anonQueriedTables.includes('user_profiles'),
    'user_profiles must be queried via user-scoped client',
  );
});

Deno.test('exportMyData includes owner-owned personal records with bounded owner filters and pages', async () => {
  const notes = Array.from({ length: 501 }, (_, i) => ({
    id: `note-${String(i).padStart(3, '0')}`, user_id: 'owner-1', body: `note ${i}`,
  }));
  notes.push({ id: 'foreign-note', user_id: 'owner-2', body: 'must not export' });
  const personalTables = [
    'feedback_events', 'guru_session_summaries', 'chat_sessions', 'user_healing_progress',
    'user_course_progress', 'user_streaks', 'user_retention_cards', 'retention_events',
    'exit_surveys', 'save_offers', 'cancellations', 'guru_core_memory', 'conversation_memories',
    'user_personas', 'user_scene_blocks', 'user_skills', 'canonical_memory_events',
    'memory_audit_events', 'canonical_memory_compaction_snapshots', 'memory_compaction_snapshots',
    'memory_deletion_receipts', 'whatsapp_account_links', 'chat_queries',
  ];
  const tables: Record<string, Array<Record<string, unknown>>> = { notes };
  for (const table of personalTables) {
    tables[table] = [{ id: `${table}-own`, user_id: 'owner-1', tenant_id: 'oneness' },
      { id: `${table}-foreign`, user_id: 'owner-2', tenant_id: 'oneness' }];
  }
  // Tenant-scoped section: the fake user has no app_metadata, so the handler
  // falls back to tenant 'default'; give the fixture rows that tenant.
  for (const row of tables.canonical_memory_events) row.tenant_id = 'default';
  tables.feedback_events[0].metadata_json = { sentinel_internal_metadata: true };
  tables.feedback_events[0].internal_review_notes = 'sentinel internal feedback field';
  tables.memory_deletion_receipts[0].store_counts = { sentinel_internal_counts: 99 };
  tables.memory_deletion_receipts[0].error = 'sentinel internal deletion error';
  tables.whatsapp_account_links = [
    { id: 'wa-own', user_id: 'owner-1', tenant_id: 'oneness', phone_number_masked: '***1234', phone_number_encrypted: 'ciphertext', phone_number_hash: 'private-hash', sync_history_consent: true },
    { id: 'wa-foreign', user_id: 'owner-2', tenant_id: 'oneness', phone_number_masked: '***9999' },
  ];
  tables.chat_queries = [
    { id: 'owner-query-1', user_id: 'owner-1', query_text: 'my question', created_at: '2026-01-01T00:00:00Z' },
    { id: 'foreign-query', user_id: 'owner-2', query_text: 'other question', created_at: '2026-01-02T00:00:00Z' },
  ];
  tables.chat_responses = Array.from({ length: 501 }, (_, i) => ({
    id: `response-owner-${i}`, query_id: 'owner-query-1', response_text: i === 0 ? 'My answer' : `My answer ${i}`,
    citations: i === 0 ? [{ title: 'Source', url: 'https://example.test/source' }] : [],
    created_at: `2026-01-01T00:00:${String(i % 60).padStart(2, '0')}Z`, faithfulness: 0.98, confidence: 0.9,
    judge_reasoning: 'internal sentinel', hallucination_flag: false,
  }));
  tables.chat_responses.push({ id: 'response-foreign', query_id: 'foreign-query', response_text: 'Another user answer', citations: [], created_at: '2026-01-02T00:00:01Z', faithfulness: 0.1 });
  const fake = makeFakeCreateClient({ userId: 'owner-1', tables });
  const res = await exportMyData(new Request('https://edge.test/export-my-data', {
    headers: { Authorization: 'Bearer valid-jwt' },
  }), {
    createClient: fake.createClient, serviceRoleKey: 'test-service-role-key',
    supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key',
  });

  assertEquals(res.status, 200, 'Personal records export status');
  const payload = await res.json();
  assert(!('phone_number_encrypted' in payload.whatsapp_account_links[0]) && !('phone_number_hash' in payload.whatsapp_account_links[0]),
    'WhatsApp export includes masked contact and consent status without encrypted secret or linkage hash');
  assert(fake.queryFilters.some((q) => q.table === 'whatsapp_account_links' && q.selectedColumns.includes('phone_number_masked') && !q.selectedColumns.includes('phone_number_encrypted')),
    'WhatsApp query must select only the masked, non-secret account fields');
  assertEquals(payload.notes.length, 501, 'Notes are paginated across the 500-row boundary');
  assert(!payload.notes.some((row: { user_id: string }) => row.user_id !== 'owner-1'), 'Foreign notes are excluded');
  assert(fake.queryFilters.some((q) => q.table === 'notes' && q.filters.some(([col, val]) => col === 'user_id' && val === 'owner-1')),
    'notes query must have an explicit caller filter');
  for (const table of personalTables) {
    const section = payload[table];
    assertEquals(section.length, 1, `${table} exports only one owned row`);
    assertEquals(section[0].user_id, 'owner-1', `${table} row belongs to caller`);
    assert(fake.queryFilters.some((q) => q.table === table && q.filters.some(([col, val]) => col === 'user_id' && val === 'owner-1')),
      `${table} query must have an explicit caller filter`);
  }
  assertEquals(payload.chat_responses.length, 501, 'Responses paginate across the 500-row boundary and exclude foreign query IDs');
  assert(!payload.chat_responses.some((row: { query_id: string }) => row.query_id === 'foreign-query'), 'Another user’s response is excluded');
  assertEquals(payload.chat_responses[0].query_id, 'owner-query-1', 'Response stays linked to the caller’s own query');
  assertEquals(payload.chat_responses[0].response_text, 'My answer', 'User-visible answer text is exported');
  assertEquals(payload.chat_responses[0].citations, [{ title: 'Source', url: 'https://example.test/source' }], 'User-visible citations are exported');
  assertEquals(payload.chat_responses[0].created_at, '2026-01-01T00:00:00Z', 'Response timestamp is exported');
  for (const internal of ['faithfulness', 'answer_relevancy', 'context_precision', 'context_recall', 'hallucination_flag', 'confidence', 'judge_reasoning']) {
    assert(!(internal in payload.chat_responses[0]), `Internal response field ${internal} is not exported`);
  }
  assert(fake.queryFilters.some((q) => q.table === 'chat_responses' && q.selectedColumns === 'id,query_id,response_text,citations,created_at'),
    'Response query uses an explicit user-facing field allowlist');
  assert(!('metadata_json' in payload.feedback_events[0]) && !('internal_review_notes' in payload.feedback_events[0]),
    'Feedback export excludes raw metadata and unreviewed internal fields');
  assert(!('store_counts' in payload.memory_deletion_receipts[0]) && !('error' in payload.memory_deletion_receipts[0]),
    'Deletion receipt export excludes internal store counts and errors');
  assert(fake.queryFilters.some((q) => q.table === 'feedback_events' && !q.selectedColumns.includes('metadata_json')),
    'Feedback query must project only user-facing fields');
  assert(fake.queryFilters.some((q) => q.table === 'memory_deletion_receipts' && q.selectedColumns === 'id,user_id,deleted_at,status'),
    'Deletion receipt query must project only user-facing status fields');
  // Push tokens, judgment records, transient payloads, and one-time account-link
  // challenges are intentionally excluded because they contain credentials or
  // internal processing data rather than durable caller-owned account content.
  for (const excluded of ['push_subscriptions', 'push_devices', 'whatsapp_link_challenges']) {
    assert(!(excluded in payload), `${excluded} stays excluded because it contains delivery credentials, transient processing payloads, or one-time account-link tokens`);
  }
});

Deno.test('exportMyData marks owner-only relations omitted when optional privilege is unavailable', async () => {
  const fake = makeFakeCreateClient({
    userId: 'owner-1',
    anonErrors: { notes: { code: '42501', message: 'service role required' } },
  });
  const res = await exportMyData(new Request('https://edge.test/export-my-data', {
    headers: { Authorization: 'Bearer valid-jwt' },
  }), {
    createClient: fake.createClient, serviceRoleKey: '',
    supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key',
  });
  assertEquals(res.status, 200, 'Readable partial export remains available');
  const payload = await res.json();
  assertEquals(payload.notes, null, 'Unreadable relation is not represented as an empty complete relation');
  assert(payload.omitted_service_role_sections.includes('notes'), 'Omitted relation is named in the export');
});

Deno.test('exportMyData skips chat_responses reads when caller has no owned query IDs', async () => {
  const fake = makeFakeCreateClient({
    userId: 'owner-1',
    tables: { chat_queries: [], chat_responses: [{ id: 'foreign-response', query_id: 'foreign-query', response_text: 'not mine' }] },
  });
  const res = await exportMyData(new Request('https://edge.test/export-my-data', {
    headers: { Authorization: 'Bearer valid-jwt' },
  }), {
    createClient: fake.createClient, serviceRoleKey: 'test-service-role-key',
    supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key',
  });
  assertEquals(res.status, 200, 'Empty caller query history still exports successfully');
  const payload = await res.json();
  assertEquals(payload.chat_responses, [], 'No owned query IDs means a complete empty response section');
  assertEquals(fake.queryFilters.filter((q) => q.table === 'chat_responses').length, 0,
    'No response-table query is issued without caller-owned query IDs');
});

Deno.test('exportMyData batches response reads for more than 200 owned query IDs', async () => {
  const ownedQueries = Array.from({ length: 205 }, (_, i) => ({
    id: `owned-query-${String(i).padStart(3, '0')}`, user_id: 'owner-1', query_text: `Question ${i}`,
  }));
  const foreignQuery = { id: 'foreign-query', user_id: 'owner-2', query_text: 'Not mine' };
  const responseRows = ownedQueries.map((query) => ({
    id: `response-${query.id}`, query_id: query.id, response_text: `Answer for ${query.id}`,
    citations: [{ title: 'Source', url: 'https://example.test/source' }], created_at: '2026-01-01T00:00:00Z',
    faithfulness: 0.99, judge_reasoning: 'internal only',
  }));
  responseRows.push({
    id: 'foreign-response', query_id: foreignQuery.id, response_text: 'Foreign answer', citations: [],
    created_at: '2026-01-01T00:00:00Z', faithfulness: 0.01, judge_reasoning: 'foreign internal only',
  });
  const fake = makeFakeCreateClient({
    userId: 'owner-1', tables: { chat_queries: [...ownedQueries, foreignQuery], chat_responses: responseRows },
  });
  const res = await exportMyData(new Request('https://edge.test/export-my-data', {
    headers: { Authorization: 'Bearer valid-jwt' },
  }), {
    createClient: fake.createClient, serviceRoleKey: 'test-service-role-key',
    supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key',
  });
  assertEquals(res.status, 200, 'Batched response export succeeds');
  const payload = await res.json();
  assertEquals(payload.chat_responses.length, 205, 'All caller response rows are exported');
  assert(!payload.chat_responses.some((row: { query_id: string }) => row.query_id === foreignQuery.id),
    'Foreign query IDs cannot pull another user’s response into the export');
  const responseReads = fake.queryFilters.filter((q) => q.table === 'chat_responses');
  const responseBatchStarts = responseReads.filter((q) => q.ranges[0]?.[0] === 0);
  assertEquals(responseBatchStarts.map((q) => q.inFilters.find(([col]) => col === 'query_id')?.[1].length), [200, 5],
    'Response query ID lists are split into bounded batches of at most 200');
  assertEquals(responseReads.map((q) => q.ranges[0]?.[0]), [0, 200, 0, 5],
    'Each bounded query-ID batch paginates deterministically through its rows');
  assert(responseReads.every((q) => q.selectedColumns === 'id,query_id,response_text,citations,created_at'),
    'Every batch uses the same user-visible field allowlist');
  const exportedFields = Object.keys(payload.chat_responses[0]).sort();
  assertEquals(exportedFields, ['citations', 'created_at', 'id', 'query_id', 'response_text'],
    'No evaluator scores or reasoning leak through batched rows');
});

Deno.test('exportMyData omits unproven service-only sections without trusting an empty RLS result', async () => {
  const fake = makeFakeCreateClient({
    userId: 'owner-1',
    // Simulate RLS returning a successful but filtered empty result even though
    // a row exists. The handler must not issue this read or claim completeness.
    tables: {
      chat_queries: [{ id: 'query-1', user_id: 'owner-1', query_text: 'private question' }],
      guru_session_summaries: [],
    },
  });
  const res = await exportMyData(new Request('https://edge.test/export-my-data', {
    headers: { Authorization: 'Bearer valid-jwt' },
  }), {
    createClient: fake.createClient, serviceRoleKey: '',
    supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key',
  });
  assertEquals(res.status, 200, 'Readable partial export remains available');
  const payload = await res.json();
  assertEquals(payload.chat_queries, null, 'Known service-only chat query data is explicitly omitted');
  assertEquals(payload.guru_session_summaries, null, 'Unproven privileged data is explicitly omitted');
  assertEquals(payload.chat_responses, null, 'Response rows are omitted when the caller’s query IDs cannot be established');
  assert(payload.omitted_service_role_sections.includes('chat_queries'), 'Service-only query section is disclosed');
  assert(payload.omitted_service_role_sections.includes('chat_responses'), 'Dependent response section omission is disclosed');
  assert(payload.omitted_service_role_sections.includes('guru_session_summaries'), 'Unproven section is disclosed');
  for (const queue of ['memory_outbox', 'pending_extractions']) {
    assertEquals(payload[queue], null, `${queue} is unavailable without a service key`);
    assert(payload.omitted_service_role_sections.includes(queue), `${queue} omission is disclosed`);
    assert(!fake.anonQueriedTables.includes(queue), `${queue} does not rely on an unproven read`);
  }
  assert(!fake.anonQueriedTables.includes('chat_queries'), 'No ambiguous RLS-filtered query is issued');
  assert(!fake.anonQueriedTables.includes('guru_session_summaries'), 'No unproven privileged read is issued');
});

Deno.test('exportMyData includes owned assistant data and discloses excluded credentials', async () => {
  const fake = makeFakeCreateClient({
    userId: 'owner-1',
    tables: {
      assistant_access: [
        { user_id: 'owner-1', assistant_id: 'asst-1', granted_via: 'invite', created_at: '2026-01-01' },
        { user_id: 'owner-2', assistant_id: 'asst-2', granted_via: 'invite', created_at: '2026-01-02' },
      ],
      assistants: [
        { id: 'asst-own', created_by: 'owner-1', name: 'My assistant', system_prompt: 'Personal prompt', invite_code: 'do-not-export' },
        { id: 'asst-foreign', created_by: 'owner-2', name: 'Other assistant', system_prompt: 'Other prompt', invite_code: 'foreign-code' },
      ],
    },
  });
  const res = await exportMyData(new Request('https://edge.test/export-my-data', {
    headers: { Authorization: 'Bearer valid-jwt' },
  }), {
    createClient: fake.createClient, serviceRoleKey: 'test-service-role-key',
    supabaseUrl: 'https://supabase.test', supabaseAnonKey: 'anon-key',
  });
  assertEquals(res.status, 200, 'Assistant export status');
  const payload = await res.json();
  assertEquals(payload.assistant_access.length, 1, 'Only caller grants are exported');
  assertEquals(payload.assistant_access[0].assistant_id, 'asst-1', 'Grant is owned by caller');
  assertEquals(payload.assistants.length, 1, 'Only assistants created by caller are exported');
  assertEquals(payload.assistants[0].system_prompt, 'Personal prompt', 'User-authored prompt is exported');
  assert(!('invite_code' in payload.assistants[0]), 'Assistant invitation credential is not exported');
  assert(fake.queryFilters.some((q) => q.table === 'assistant_access' && q.filters.some(([col, val]) => col === 'user_id' && val === 'owner-1') && q.orderBy.includes('assistant_id')),
    'Assistant grants have caller filter and stable ordering');
  assert(fake.queryFilters.some((q) => q.table === 'assistants' && q.filters.some(([col, val]) => col === 'created_by' && val === 'owner-1') && q.orderBy.includes('id') && !q.selectedColumns.includes('invite_code')),
    'Assistant rows have creator filter, stable ordering, and no invitation credential');
  assert(Array.isArray(payload.not_exported_sections), 'Export explains intentionally excluded sections');
  const exclusions = Object.fromEntries(payload.not_exported_sections.map((item: { section: string; reason: string }) => [item.section, item.reason]));
  for (const section of ['push_subscriptions', 'push_devices', 'assistant_invite_codes', 'chat_response_internal_scoring', 'memory_outbox_other_payload_fields', 'pending_extractions_other_payload_fields', 'whatsapp_link_challenges']) {
    assert(typeof exclusions[section] === 'string' && exclusions[section].length > 0,
      `${section} must include a concrete exclusion reason`);
  }
});

Deno.test('exportMyData fails closed (500) when a service-role or user-scoped section errors', async () => {
  const fake = makeFakeCreateClient({
    userId: 'seeker-err',
    serviceErrors: {
      seeker_comprehension_signals: { code: '42501', message: 'unexpected denial under service key' },
    },
  });
  const res = await exportMyData(
    new Request('https://edge.test/export-my-data', {
      method: 'GET',
      headers: { Authorization: 'Bearer valid-jwt' },
    }),
    {
      createClient: fake.createClient,
      serviceRoleKey: 'test-service-role-key',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
    },
  );
  assertEquals(res.status, 500, 'Service-role query error must fail closed with 500');
  assertEquals(res.headers.get('Cache-Control'), 'private, no-store', '500 Cache-Control');
  assertEquals(
    await res.json(),
    { error: 'An internal error occurred. Please try again.' },
    'Generic 500 error body',
  );
});
