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
}

function makeFakeCreateClient(store: FakeExportStore) {
  const notebookItemQueries: Array<{ batch: string[]; start: number; end: number }> = [];
  const clientCreations: Array<{ url: string; key: string }> = [];
  const serviceQueriedTables: string[] = [];
  const anonQueriedTables: string[] = [];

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
      return {
        select(_cols: string) {
          return this;
        },
        eq(_col: string, _val: unknown) {
          return this;
        },
        in(col: string, vals: string[]) {
          if (table === 'study_notebook_items' && col === 'notebook_id') {
            inBatch = vals;
          }
          return this;
        },
        order(_col: string) {
          return this;
        },
        maybeSingle() {
          const err = isServiceRole ? store.serviceErrors?.[table] : store.anonErrors?.[table];
          if (err) return Promise.resolve({ data: null, error: err });
          return Promise.resolve({ data: store.profile ?? null, error: null });
        },
        range(start: number, end: number) {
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

Deno.test('exportMyData reports deduplicated omitted_service_role_sections when service role key is unavailable', async () => {
  const notebooks = Array.from({ length: 205 }, (_, i) => ({ id: `nb-${i}`, user_id: 'u-anon' }));
  // First test: all service-scoped tables deny anon access (42501 / 42P01 / PGRST205)
  const fakeDeniedAll = makeFakeCreateClient({
    userId: 'u-anon',
    email: 'anon@example.test',
    tables: {
      user_profiles: [{ user_id: 'u-anon', spiritual_level: 'beginner' }],
    },
    anonErrors: {
      memory_consent_receipts: { code: '42501', message: 'permission denied' },
      seeker_comprehension_signals: { code: '42501', message: 'permission denied' },
      learning_path_progress: { code: '42P01', message: 'relation missing' },
      study_notebooks: { code: '42501', message: 'permission denied' },
      user_episodes: { code: 'PGRST205', message: 'schema cache miss' },
    },
  });

  const resAll = await exportMyData(
    new Request('https://edge.test/export-my-data', {
      method: 'GET',
      headers: { Authorization: 'Bearer user-jwt' },
    }),
    {
      createClient: fakeDeniedAll.createClient,
      serviceRoleKey: '',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
    },
  );

  assertEquals(resAll.status, 200, 'Graceful omission status');
  assertEquals(resAll.headers.get('Cache-Control'), 'private, no-store', '200 Cache-Control');
  const bodyAll = await resAll.json();
  assertEquals(bodyAll.memory_consent_receipts, null, 'Omitted receipts must be null');
  assertEquals(bodyAll.seeker_comprehension_signals, null, 'Omitted signals must be null');
  assertEquals(bodyAll.learning_path_progress, null, 'Omitted progress must be null');
  assertEquals(bodyAll.study_notebooks, null, 'Omitted notebooks must be null');
  assertEquals(bodyAll.study_notebook_items, null, 'Omitted notebook items must be null');
  assertEquals(bodyAll.user_episodes, null, 'Omitted episodes must be null');
  assertEquals(
    bodyAll.omitted_service_role_sections,
    [
      'learning_path_progress',
      'memory_consent_receipts',
      'seeker_comprehension_signals',
      'study_notebook_items',
      'study_notebooks',
      'user_episodes',
    ],
    'omitted_service_role_sections must list unique sorted omitted tables',
  );

  // Second test: study_notebooks readable (>200 notebooks), study_notebook_items denied across chunks
  const fakeDeniedItems = makeFakeCreateClient({
    userId: 'u-anon-2',
    tables: {
      study_notebooks: notebooks,
    },
    anonErrors: {
      study_notebook_items: { code: '42501', message: 'permission denied' },
    },
  });

  const resItems = await exportMyData(
    new Request('https://edge.test/export-my-data', {
      method: 'POST',
      headers: { Authorization: 'Bearer user-jwt' },
    }),
    {
      createClient: fakeDeniedItems.createClient,
      serviceRoleKey: '',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
    },
  );
  assertEquals(resItems.status, 200, 'Partial omission when only items denied');
  const bodyItems = await resItems.json();
  assertEquals(bodyItems.study_notebook_items, null, 'Denied items must be null');
  assertEquals(
    bodyItems.omitted_service_role_sections,
    ['study_notebook_items'],
    'omitted_service_role_sections deduplicated',
  );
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
      canonical_memories: [{ id: 'cm-1', user_id: 'seeker-99', statement: 'Practice morning breath' }],
      guru_memories: [{ id: 'gm-1', user_id: 'seeker-99', content: 'Quiet mind' }],
      meditation_sessions: [{ id: 'ms-1', user_id: 'seeker-99', duration_seconds: 600 }],
      memory_consent_receipts: [{ id: 'mcr-1', user_id: 'seeker-99', granted: true }],
      seeker_comprehension_signals: [{ id: 'scs-1', user_id: 'seeker-99', signal_type: 'needs_example' }],
      learning_path_progress: [{ id: 'lpp-1', user_id: 'seeker-99', step: 'intro' }],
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
    [{ id: 'mcr-1', user_id: 'seeker-99', granted: true }],
    'memory_consent_receipts populated',
  );
  assertEquals(
    payload.seeker_comprehension_signals,
    [{ id: 'scs-1', user_id: 'seeker-99', signal_type: 'needs_example' }],
    'seeker_comprehension_signals populated',
  );
  assertEquals(
    payload.learning_path_progress,
    [{ id: 'lpp-1', user_id: 'seeker-99', step: 'intro' }],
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
