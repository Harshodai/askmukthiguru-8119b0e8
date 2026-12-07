import type { SupabaseClient } from 'https://esm.sh/@supabase/supabase-js@2.45.0';
import {
  CASCADE_LEDGER_TABLES,
  deleteMyAccount,
  type DeleteTable,
} from './handler.ts';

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

interface QueryLog {
  table: string;
  op: 'select' | 'delete';
  filterType?: 'eq' | 'in';
  filterCol?: string;
  filterVal?: unknown;
}

interface FakeAdminConfig {
  userId?: string;
  getUserError?: { message: string } | null;
  conversations?: Array<{ id: string }>;
  notebooks?: Array<{ id: string }>;
  tableErrors?: Record<string, { code?: string; message: string } | null>;
  deleteUserError?: { message: string } | null;
}

function makeFakeDeps(config: FakeAdminConfig = {}) {
  const userId = config.userId ?? 'user-123';
  const queryLogs: QueryLog[] = [];
  const deleteUserCalls: string[] = [];
  const softDeleteFlags: Array<boolean | undefined> = [];
  const fetchCalls: Array<{ url: string; method?: string; auth?: string | null }> = [];
  const createClientCalls: Array<{ url: string; key: string }> = [];

  const adminClient = {
    from(table: string) {
      let op: 'select' | 'delete' = 'select';
      return {
        select(_cols: string) {
          op = 'select';
          return this;
        },
        delete() {
          op = 'delete';
          return this;
        },
        eq(col: string, val: unknown) {
          queryLogs.push({ table, op, filterType: 'eq', filterCol: col, filterVal: val });
          if (op === 'select' && table === 'conversations') {
            return Promise.resolve({
              data: config.conversations ?? [],
              error: config.tableErrors?.['conversations:select'] ?? null,
            });
          }
          if (op === 'select' && table === 'study_notebooks') {
            return Promise.resolve({
              data: config.notebooks ?? [],
              error: config.tableErrors?.['study_notebooks:select'] ?? null,
            });
          }
          return Promise.resolve({
            data: null,
            error: config.tableErrors?.[table] ?? null,
          });
        },
        in(col: string, vals: unknown[]) {
          queryLogs.push({
            table,
            op,
            filterType: 'in',
            filterCol: col,
            filterVal: vals,
          });
          return Promise.resolve({
            data: null,
            error: config.tableErrors?.[table] ?? null,
          });
        },
      };
    },
    auth: {
      admin: {
        deleteUser(id: string, shouldSoftDelete?: boolean) {
          deleteUserCalls.push(id);
          softDeleteFlags.push(shouldSoftDelete);
          queryLogs.push({ table: 'auth.users', op: 'delete', filterType: 'eq', filterCol: 'id', filterVal: id });
          return Promise.resolve({
            data: null,
            error: config.deleteUserError ?? null,
          });
        },
      },
    },
  };

  const userClient = {
    auth: {
      getUser() {
        if (config.getUserError) {
          return Promise.resolve({ data: { user: null }, error: config.getUserError });
        }
        return Promise.resolve({
          data: { user: userId ? { id: userId } : null },
          error: null,
        });
      },
    },
  };

  const createClient = ((url: string, key: string) => {
    createClientCalls.push({ url, key });
    if (key === 'service-role-key') {
      return adminClient as unknown as SupabaseClient;
    }
    return userClient as unknown as SupabaseClient;
  }) as unknown as NonNullable<Parameters<typeof deleteMyAccount>[1]>['createClient'];

  const makeFetch = (status = 200, body: unknown = { status: 'ok', restore_protection: 'confirmed' }): typeof fetch =>
    ((input: string | URL | Request, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      fetchCalls.push({
        url: String(input),
        method: init?.method,
        auth: headers.get('Authorization'),
      });
      return Promise.resolve(
        new Response(typeof body === 'string' ? body : JSON.stringify(body), {
          status,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
    }) as typeof fetch;

  return {
    createClient,
    makeFetch,
    queryLogs,
    deleteUserCalls,
    softDeleteFlags,
    fetchCalls,
    createClientCalls,
  };
}

Deno.test('deleteMyAccount handles OPTIONS preflight', async () => {
  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', { method: 'OPTIONS' }),
  );
  assertEquals(res.status, 200, 'OPTIONS status');
  assertEquals(await res.text(), 'ok', 'OPTIONS body');
  assertEquals(res.headers.get('Access-Control-Allow-Origin'), '*', 'CORS origin');
});

Deno.test('deleteMyAccount returns 401 when Authorization header is missing', async () => {
  const deps = makeFakeDeps();
  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', { method: 'POST' }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );
  assertEquals(res.status, 401, 'Missing auth status');
  assertEquals(await res.json(), { error: 'Missing Authorization header' }, 'Missing auth body');
  assertEquals(deps.createClientCalls.length, 0, 'Should not create clients without Authorization');
  assertEquals(deps.fetchCalls.length, 0, 'Should not call backend without Authorization');
});

Deno.test('deleteMyAccount returns 401 when bearer session is invalid', async () => {
  const deps = makeFakeDeps({ getUserError: { message: 'jwt expired' } });
  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer bad-token' },
    }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );
  assertEquals(res.status, 401, 'Invalid session status');
  assertEquals(await res.json(), { error: 'Invalid session' }, 'Invalid session body');
  assertEquals(deps.fetchCalls.length, 0, 'Should not call backend on invalid session');
  assertEquals(deps.deleteUserCalls.length, 0, 'Should not delete auth user on invalid session');
});

Deno.test('deleteMyAccount fails closed (500) when BACKEND_URL is unset', async () => {
  const deps = makeFakeDeps();
  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(),
      backendUrl: '',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );
  assertEquals(res.status, 500, 'Missing BACKEND_URL must fail closed');
  assertEquals(
    await res.json(),
    { error: 'Account deletion did not complete. Please contact support.' },
    'Generic 500 body',
  );
  assertEquals(deps.fetchCalls.length, 0, 'Must not fetch when BACKEND_URL missing');
  assertEquals(deps.queryLogs.length, 0, 'Must not delete DB rows before backend purge');
  assertEquals(deps.deleteUserCalls.length, 0, 'Must not delete auth user');
});

Deno.test('deleteMyAccount fails closed (500) when backend purge-memory fails or rejects confirmation', async () => {
  for (const scenario of [
    { status: 503, body: { detail: 'redis down' } },
    { status: 200, body: { status: 'partial' } },
    { status: 200, body: { status: 'ok', restore_protection: 'pending' } },
    { status: 200, body: { status: 'ok' } },
  ]) {
    const deps = makeFakeDeps();
    const res = await deleteMyAccount(
      new Request('https://edge.test/delete-my-account', {
        method: 'POST',
        headers: { Authorization: 'Bearer valid-token' },
      }),
      {
        createClient: deps.createClient,
        fetch: deps.makeFetch(scenario.status, scenario.body),
        backendUrl: 'https://backend.test/',
        supabaseUrl: 'https://supabase.test',
        supabaseAnonKey: 'anon-key',
        serviceRoleKey: 'service-role-key',
      },
    );
    assertEquals(res.status, 500, `Backend purge failure (${scenario.status}) must return 500`);
    assertEquals(deps.fetchCalls.length, 1, 'Expected single backend purge call');
    assertEquals(
      deps.fetchCalls[0],
      {
        url: 'https://backend.test/api/account/purge-memory',
        method: 'DELETE',
        auth: 'Bearer valid-token',
      },
      'Backend purge request details',
    );
    assertEquals(deps.queryLogs.length, 0, 'Must abort before Postgres deletions');
    assertEquals(deps.deleteUserCalls.length, 0, 'Must abort before auth.admin.deleteUser');
  }
});

Deno.test('deleteMyAccount deletes children before parents across >200 ID batches and returns ok', async () => {
  const conversations = Array.from({ length: 405 }, (_, idx) => ({ id: `conv-${idx}` }));
  const notebooks = Array.from({ length: 205 }, (_, idx) => ({ id: `nb-${idx}` }));
  const deps = makeFakeDeps({ userId: 'seeker-42', conversations, notebooks });

  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );

  assertEquals(res.status, 200, 'Happy path status');
  assertEquals(await res.json(), { ok: true }, 'Happy path payload');
  assertEquals(deps.deleteUserCalls, ['seeker-42'], 'Expected deleteUser call');

  const chatMessageDeletes = deps.queryLogs.filter(
    (entry) => entry.table === 'chat_messages' && entry.op === 'delete',
  );
  assertEquals(
    chatMessageDeletes.map((entry) => (entry.filterVal as string[]).length),
    [200, 200, 5],
    'chat_messages must be batched by 200',
  );
  assert(
    chatMessageDeletes.every((entry) => entry.filterCol === 'conversation_id'),
    'chat_messages must filter by conversation_id',
  );

  const firstChatMsgDeleteIdx = deps.queryLogs.findIndex((e) => e.table === 'chat_messages');
  const lastChatMsgDeleteIdx = deps.queryLogs.findLastIndex((e) => e.table === 'chat_messages');
  const convDeleteIdx = deps.queryLogs.findIndex(
    (e) => e.table === 'conversations' && e.op === 'delete',
  );
  assert(
    firstChatMsgDeleteIdx >= 0 && lastChatMsgDeleteIdx < convDeleteIdx,
    'All chat_messages batches must delete before conversations parent',
  );

  const notebookItemDeletes = deps.queryLogs.filter(
    (entry) => entry.table === 'study_notebook_items' && entry.op === 'delete',
  );
  assertEquals(
    notebookItemDeletes.map((entry) => (entry.filterVal as string[]).length),
    [200, 5],
    'study_notebook_items must be batched by 200',
  );
  assert(
    notebookItemDeletes.every((entry) => entry.filterCol === 'notebook_id'),
    'study_notebook_items must filter by notebook_id',
  );

  const lastNotebookItemDeleteIdx = deps.queryLogs.findLastIndex(
    (e) => e.table === 'study_notebook_items',
  );
  const notebookDeleteIdx = deps.queryLogs.findIndex(
    (e) => e.table === 'study_notebooks' && e.op === 'delete',
  );
  assert(
    lastNotebookItemDeleteIdx >= 0 && lastNotebookItemDeleteIdx < notebookDeleteIdx,
    'All study_notebook_items batches must delete before study_notebooks parent',
  );

  const profilesDelete = deps.queryLogs.find(
    (e) => e.table === 'profiles' && e.op === 'delete',
  );
  assertEquals(profilesDelete?.filterCol, 'id', 'profiles must filter by id');
  assertEquals(profilesDelete?.filterVal, 'seeker-42', 'profiles id value');
  for (const table of ['memory_consent_receipts', 'user_profiles']) {
    const deletion = deps.queryLogs.find((entry) => entry.table === table && entry.op === 'delete');
    assertEquals(deletion?.filterCol, 'user_id', `${table} must be deleted by user_id`);
    assertEquals(deletion?.filterVal, 'seeker-42', `${table} deletion must be scoped to the account`);
  }

  const accessDelete = deps.queryLogs.find(
    (e) => e.table === 'assistant_access' && e.op === 'delete',
  );
  assertEquals(accessDelete?.filterCol, 'user_id', 'assistant grants must be scoped to deleting user');
  assertEquals(accessDelete?.filterVal, 'seeker-42', 'assistant grants must use authenticated user ID');
  const assistantsDelete = deps.queryLogs.find(
    (e) => e.table === 'assistants' && e.op === 'delete',
  );
  assertEquals(assistantsDelete?.filterCol, 'created_by', 'assistant content must be scoped to owner');
  assertEquals(assistantsDelete?.filterVal, 'seeker-42', 'only authenticated user owned assistants are removed');
  assert(
    deps.queryLogs.findIndex((e) => e.table === 'assistant_access' && e.op === 'delete') <
      deps.queryLogs.findIndex((e) => e.table === 'assistants' && e.op === 'delete'),
    'User grants must be removed before owned assistant rows',
  );
  assert(
    deps.queryLogs.findIndex((e) => e.table === 'assistants' && e.op === 'delete') <
      deps.queryLogs.findIndex((e) => e.table === 'auth.users' && e.op === 'delete'),
    'Owned assistant cleanup must complete before auth deletion',
  );
});

Deno.test('deleteMyAccount fails closed if assistant grants or owned assistant cleanup fails', async () => {
  for (const table of ['assistant_access', 'assistants']) {
    const deps = makeFakeDeps({
      userId: 'owner-7',
      tableErrors: { [table]: { code: '42501', message: 'permission denied' } },
    });
    const res = await deleteMyAccount(
      new Request('https://edge.test/delete-my-account', {
        method: 'POST',
        headers: { Authorization: 'Bearer valid-token' },
      }),
      {
        createClient: deps.createClient,
        fetch: deps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
        backendUrl: 'https://backend.test',
        supabaseUrl: 'https://supabase.test',
        supabaseAnonKey: 'anon-key',
        serviceRoleKey: 'service-role-key',
      },
    );

    assertEquals(res.status, 500, `${table} failure must stop deletion`);
    assertEquals(deps.deleteUserCalls.length, 0, `auth owner key must remain until ${table} cleanup succeeds`);
    assert(
      deps.queryLogs.some((entry) => entry.table === table && entry.op === 'delete'),
      `Expected attempted cleanup for ${table}`,
    );
  }
});

Deno.test('deleteMyAccount tolerates 42501/permission denied ONLY on CASCADE_LEDGER_TABLES before deleteUser', async () => {
  const cascadeErrors: Record<string, { code?: string; message: string }> = {};
  for (const table of CASCADE_LEDGER_TABLES) {
    cascadeErrors[table] =
      table === 'memory_deletion_receipts'
        ? { message: 'permission denied for table memory_deletion_receipts' }
        : { code: '42501', message: `permission denied for table ${table}` };
  }

  const deps = makeFakeDeps({ userId: 'seeker-cascade', tableErrors: cascadeErrors });
  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );

  assertEquals(res.status, 200, '42501 on CASCADE_LEDGER_TABLES must be deferred to deleteUser');
  assertEquals(await res.json(), { ok: true }, 'Expected ok after deferred cascade');
  assertEquals(deps.deleteUserCalls, ['seeker-cascade'], 'auth.admin.deleteUser must execute');
});

Deno.test('deleteMyAccount fails closed (500) on 42501 for non-cascade tables or non-42501 errors', async () => {
  const failureCases: Array<{ table: DeleteTable | 'meditation_sessions' | 'profiles'; err: { code?: string; message: string } }> = [
    { table: 'notes', err: { code: '42501', message: 'permission denied for table notes' } },
    { table: 'user_profiles', err: { code: '42501', message: 'permission denied for table user_profiles' } },
    {
      table: 'seeker_comprehension_signals',
      err: { code: '42501', message: 'permission denied for table seeker_comprehension_signals' },
    },
    {
      table: 'memory_consent_receipts',
      err: { code: '23503', message: 'unexpected constraint error' },
    },
    { table: 'meditation_sessions', err: { code: '42501', message: 'permission denied' } },
    { table: 'profiles', err: { code: '42501', message: 'permission denied' } },
  ];

  for (const testCase of failureCases) {
    const deps = makeFakeDeps({
      tableErrors: { [testCase.table]: testCase.err },
    });
    const res = await deleteMyAccount(
      new Request('https://edge.test/delete-my-account', {
        method: 'POST',
        headers: { Authorization: 'Bearer valid-token' },
      }),
      {
        createClient: deps.createClient,
        fetch: deps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
        backendUrl: 'https://backend.test',
        supabaseUrl: 'https://supabase.test',
        supabaseAnonKey: 'anon-key',
        serviceRoleKey: 'service-role-key',
      },
    );
    assertEquals(
      res.status,
      500,
      `Failure on ${testCase.table} (${testCase.err.code}) must fail closed with 500`,
    );
    assertEquals(
      deps.deleteUserCalls.length,
      0,
      `Must NOT call auth.admin.deleteUser when ${testCase.table} fails`,
    );
  }
});

Deno.test('deleteMyAccount fails closed and repeats scoped cleanup on retry after Auth failure', async () => {
  const config: FakeAdminConfig = { deleteUserError: { message: 'auth deletion failed' } };
  const deps = makeFakeDeps(config);
  const options = {
    createClient: deps.createClient,
    fetch: deps.makeFetch(),
    backendUrl: 'https://backend.test',
    supabaseUrl: 'https://supabase.test',
    supabaseAnonKey: 'anon-key',
    serviceRoleKey: 'service-role-key',
  };
  const request = () => new Request('https://edge.test/delete-my-account', {
    method: 'POST',
    headers: { Authorization: 'Bearer valid-token' },
  });

  const failed = await deleteMyAccount(request(), options);
  assertEquals(failed.status, 500, 'deleteUser error must fail closed');
  assertEquals(deps.deleteUserCalls, ['user-123'], 'Expected one Auth deletion attempt');

  config.deleteUserError = null;
  const retried = await deleteMyAccount(request(), options);
  assertEquals(retried.status, 200, 'Current owner must be able to retry after an Auth error');
  assertEquals(deps.deleteUserCalls, ['user-123', 'user-123'], 'Both attempts must use the same owner');
  assertEquals(deps.softDeleteFlags, [false, false], 'Both attempts must trigger Auth FK cascades');
  for (const [table, column] of [['assistants', 'created_by'], ['assistant_access', 'user_id']]) {
    const deletes = deps.queryLogs.filter((log) => log.table === table && log.op === 'delete');
    assertEquals(deletes.map(({ filterCol, filterVal }) => [filterCol, filterVal]), [
      [column, 'user-123'],
      [column, 'user-123'],
    ], `Both attempts must scope ${table} cleanup to the same owner`);
  }
});

// Row X1: learning_path_progress is erased by handler.ts but had no assertion, so a
// refactor dropping it from the table list would have passed silently.
Deno.test('deleteMyAccount deletes learning_path_progress scoped to the user', async () => {
  const deps = makeFakeDeps({ userId: 'seeker-42' });

  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );

  assertEquals(res.status, 200, 'learning_path_progress deletion status');
  const deletion = deps.queryLogs.find(
    (e) => e.table === 'learning_path_progress' && e.op === 'delete',
  );
  assertEquals(deletion?.filterCol, 'user_id', 'learning_path_progress must be deleted by user_id');
  assertEquals(deletion?.filterVal, 'seeker-42', 'deletion must be scoped to the account');
  assert(
    deps.queryLogs.findIndex((e) => e.table === 'learning_path_progress' && e.op === 'delete') <
      deps.queryLogs.findIndex((e) => e.table === 'auth.users' && e.op === 'delete'),
    'learning_path_progress must be removed before auth deletion',
  );
});

Deno.test('deleteMyAccount fails closed if learning_path_progress deletion fails', async () => {
  const deps = makeFakeDeps({
    userId: 'seeker-42',
    tableErrors: {
      learning_path_progress: { code: '42501', message: 'permission denied' },
    },
  });

  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );

  assertEquals(res.status, 500, 'learning_path_progress failure must stop deletion');
  assertEquals(deps.deleteUserCalls.length, 0, 'auth user must not be deleted on failure');
});

Deno.test('deleteMyAccount deletes facilitator_followups by created_by and fails closed on non-missing errors', async () => {
  const deps = makeFakeDeps({ userId: 'facilitator-7' });
  const res = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: deps.createClient,
      fetch: deps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );
  assertEquals(res.status, 200, 'facilitator_followups deletion status');
  const deletion = deps.queryLogs.find(
    (e) => e.table === 'facilitator_followups' && e.op === 'delete',
  );
  assertEquals(deletion?.filterCol, 'created_by', 'facilitator_followups must filter by created_by');
  assertEquals(deletion?.filterVal, 'facilitator-7', 'facilitator_followups must scope to actor');
  assert(
    deps.queryLogs.findIndex((e) => e.table === 'facilitator_followups' && e.op === 'delete') <
      deps.queryLogs.findIndex((e) => e.table === 'auth.users' && e.op === 'delete'),
    'facilitator_followups must be removed before auth deletion',
  );

  const missingDeps = makeFakeDeps({
    userId: 'facilitator-7',
    tableErrors: {
      facilitator_followups: { code: 'PGRST205', message: 'Could not find the table' },
    },
  });
  const missingRes = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: missingDeps.createClient,
      fetch: missingDeps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );
  assertEquals(missingRes.status, 200, 'Pre-migration missing facilitator_followups is tolerated');

  const permDeps = makeFakeDeps({
    userId: 'facilitator-7',
    tableErrors: {
      facilitator_followups: { code: '42501', message: 'permission denied' },
    },
  });
  const permRes = await deleteMyAccount(
    new Request('https://edge.test/delete-my-account', {
      method: 'POST',
      headers: { Authorization: 'Bearer valid-token' },
    }),
    {
      createClient: permDeps.createClient,
      fetch: permDeps.makeFetch(200, { status: 'ok', restore_protection: 'confirmed' }),
      backendUrl: 'https://backend.test',
      supabaseUrl: 'https://supabase.test',
      supabaseAnonKey: 'anon-key',
      serviceRoleKey: 'service-role-key',
    },
  );
  assertEquals(permRes.status, 500, 'Permission denied on facilitator_followups must fail closed');
  assertEquals(permDeps.deleteUserCalls.length, 0, 'auth user must stay intact on failure');
});
