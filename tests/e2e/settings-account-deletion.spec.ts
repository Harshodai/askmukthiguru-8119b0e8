/**
 * Real-stack Settings DSAR export & immediate account deletion E2E.
 *
 * Exercises against a disposable local Supabase (Auth + PostgREST + Edge
 * Functions) + Python backend:
 *   1. Real /auth UI sign-in and navigation to /profile?tab=settings
 *   2. Signed Settings "Export cloud data" -> real Edge export-my-data -> JSON
 *      download with completeness + single-owner scope verification
 *   3. Signed Settings "Delete Account" -> CancelFlow -> "Delete immediately"
 *      -> real Edge delete-my-account -> Python /api/account/purge-memory
 *      cascade -> Auth hard deletion
 *   4. Post-deletion verification across Auth, user_profiles, memories,
 *      sessions, notes, assistant_access, and assistants (proving owned
 *      assistants are deleted rather than orphaned, while other users and
 *      historical created_by IS NULL curated assistants survive).
 */
import { randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { expect, test, type Page } from '@playwright/test';
import {
  discoverLocalSupabaseConfig,
  dismissCookieBanner,
  dismissSafetyDisclaimer,
  type SupabaseConfig,
} from './support';

test.skip(
  process.env.SETTINGS_ACCOUNT_DELETION_DISPOSABLE !== '1',
  'Opt-in disposable local Supabase Auth/Edge + Python backend stack only.',
);

const PASSWORD = process.env.E2E_TEST_PASSWORD ?? 'Password123!x'; // gitleaks:allow

function requireLoopbackOrigin(rawUrl: string | undefined, label: string): string {
  if (!rawUrl) {
    throw new Error(`${label} is required for disposable settings-account-deletion E2E.`);
  }
  const parsed = new URL(rawUrl);
  if (
    parsed.protocol !== 'http:' ||
    !['127.0.0.1', 'localhost', '[::1]'].includes(parsed.hostname)
  ) {
    throw new Error(`${label} must resolve to a loopback HTTP origin.`);
  }
  return parsed.origin;
}

function adminHeaders(cfg: SupabaseConfig): Record<string, string> {
  return {
    apikey: cfg.serviceRoleKey,
    Authorization: `Bearer ${cfg.serviceRoleKey}`,
    'Content-Type': 'application/json',
    Prefer: 'return=representation',
  };
}

async function createSyntheticUser(
  cfg: SupabaseConfig,
  prefix: string,
): Promise<{ id: string; email: string; password: string }> {
  const email = `${prefix}-${randomUUID().replace(/-/g, '').slice(0, 12)}@gmail.com`;
  const res = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users`, {
    method: 'POST',
    headers: adminHeaders(cfg),
    body: JSON.stringify({
      email,
      password: PASSWORD,
      email_confirm: true,
      user_metadata: {
        onboarding_completed: true,
        preferred_language: 'en',
        age_confirmed: true,
      },
    }),
  });
  if (!res.ok) {
    throw new Error(`createSyntheticUser ${email} failed: ${res.status} ${await res.text()}`);
  }
  const created = (await res.json()) as { id?: string };
  if (!created.id) {
    throw new Error('Local Auth did not return a user id.');
  }
  return { id: created.id, email, password: PASSWORD };
}

async function signInToken(
  cfg: SupabaseConfig,
  email: string,
  password: string,
): Promise<string> {
  const res = await fetch(`${cfg.supabaseUrl}/auth/v1/token?grant_type=password`, {
    method: 'POST',
    headers: { apikey: cfg.anonKey, 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  if (!res.ok) {
    throw new Error(`signInToken ${email} failed: ${res.status} ${await res.text()}`);
  }
  const body = (await res.json()) as { access_token?: string };
  if (!body.access_token) {
    throw new Error('Local Auth did not issue an access token.');
  }
  return body.access_token;
}

async function adminInsert(
  cfg: SupabaseConfig,
  table: string,
  row: Record<string, unknown>,
  upsertOnConflict?: string,
): Promise<Record<string, unknown>> {
  const headers = adminHeaders(cfg);
  if (upsertOnConflict) {
    headers.Prefer = 'resolution=merge-duplicates,return=representation';
  }
  const qs = upsertOnConflict ? `?on_conflict=${encodeURIComponent(upsertOnConflict)}` : '';
  const res = await fetch(`${cfg.supabaseUrl}/rest/v1/${table}${qs}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(row),
  });
  if (!res.ok) {
    throw new Error(`adminInsert ${table} failed: ${res.status} ${await res.text()}`);
  }
  const rows = (await res.json()) as Record<string, unknown>[];
  return rows[0] ?? row;
}

/**
 * The memory-consent triggers refuse user_profiles / canonical_memories rows without an
 * active receipt, so fixtures record the same grant a seeker gives in the consent flow.
 */
async function grantMemoryConsent(cfg: SupabaseConfig, userId: string): Promise<void> {
  await adminInsert(cfg, 'memory_consent_receipts', {
    user_id: userId,
    tenant_id: 'oneness',
    consent_version: 'memory-v1',
    granted: true,
    source: 'user_explicit',
  });
}

// user_profiles.created_at/updated_at are NOT NULL float8 epoch seconds with no default
// (20260516190000_user_memory.sql), so a fixture row must supply them.
const nowEpochSeconds = (): number => Date.now() / 1000;

/**
 * Fixture only: mirror the Auth user into the disposable backend DB's auth.users shell so the
 * backend's erasure receipt (FK to auth.users) can be written. The purge route itself is real.
 */
async function mirrorUserIntoBackendDb(backendUrl: string, userId: string): Promise<void> {
  const res = await fetch(`${backendUrl}/__test/mirror-auth-user/${userId}`, {
    method: 'POST',
    headers: { 'X-Fixture-Key': 'settings-deletion-fixture-only' },
  });
  if (!res.ok) {
    throw new Error(`mirrorUserIntoBackendDb failed: ${res.status} ${await res.text()}`);
  }
}

const FIXTURE_HEADERS = { 'X-Fixture-Key': 'settings-deletion-fixture-only' };

interface BackendResidue {
  qdrant: number;
  memgraph: number;
  redis: number;
  postgres: Record<string, number>;
  jsonl_files_with_user_id: number;
  receipts: { status: string; store_counts: Record<string, number> }[];
}

/** Fixture only: seed personal data for the user into every real disposable backend store. */
async function seedBackendStores(backendUrl: string, userId: string): Promise<void> {
  const res = await fetch(`${backendUrl}/__test/seed-backend-stores/${userId}`, {
    method: 'POST',
    headers: FIXTURE_HEADERS,
  });
  if (!res.ok) throw new Error(`seedBackendStores failed: ${res.status} ${await res.text()}`);
  if (!(await res.json()).vector_and_graph_written) throw new Error('Qdrant/Memgraph seed failed');
}

/** What each real backend store still holds for the user (read from the stores themselves). */
async function backendResidue(backendUrl: string, userId: string): Promise<BackendResidue> {
  const res = await fetch(`${backendUrl}/__test/backend-residue/${userId}`, { headers: FIXTURE_HEADERS });
  if (!res.ok) throw new Error(`backendResidue failed: ${res.status} ${await res.text()}`);
  return (await res.json()) as BackendResidue;
}

async function adminSelect(
  cfg: SupabaseConfig,
  table: string,
  filters: Record<string, string>,
): Promise<Record<string, unknown>[]> {
  const qs = new URLSearchParams({ select: '*', ...filters });
  const res = await fetch(`${cfg.supabaseUrl}/rest/v1/${table}?${qs.toString()}`, {
    headers: adminHeaders(cfg),
  });
  if (!res.ok) {
    throw new Error(`adminSelect ${table} failed: ${res.status} ${await res.text()}`);
  }
  return (await res.json()) as Record<string, unknown>[];
}

async function adminDeleteByFilter(
  cfg: SupabaseConfig,
  table: string,
  filters: Record<string, string>,
): Promise<void> {
  const qs = new URLSearchParams(filters);
  await fetch(`${cfg.supabaseUrl}/rest/v1/${table}?${qs.toString()}`, {
    method: 'DELETE',
    headers: adminHeaders(cfg),
  }).catch(() => undefined);
}

async function adminDeleteUser(cfg: SupabaseConfig, userId: string): Promise<void> {
  await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${userId}`, {
    method: 'DELETE',
    headers: adminHeaders(cfg),
  }).catch(() => undefined);
}

async function signInViaAuthUI(page: Page, email: string, password: string): Promise<void> {
  await page.goto('/auth');
  await page.locator('#email').fill(email);
  await page.locator('#password').fill(password);
  await dismissSafetyDisclaimer(page);
  await dismissCookieBanner(page);
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  const languageHeading = page.getByRole('heading', { name: /choose your language/i });
  if (
    await languageHeading
      .waitFor({ state: 'visible', timeout: 8_000 })
      .then(() => true, () => false)
  ) {
    await page.getByRole('button', { name: /^continue$/i }).click();
  }
  await page.waitForURL((url) => !/^\/auth(\/|$)/.test(url.pathname), { timeout: 15_000 });
}

/** Walk the retention flow to the final "Permanently Delete" step, as a seeker would. */
async function openImmediateDeleteDialog(page: Page) {
  await page.locator('details summary', { hasText: /delete account/i }).click();
  await page.getByRole('button', { name: /delete account/i }).click();

  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: /continue to cancellation/i }).click();
  await dialog.getByRole('radio', { name: /completed my journey/i }).click();
  await dialog.getByRole('button', { name: /^continue$/i }).click();
  await dialog.getByRole('button', { name: /no thanks, continue cancellation/i }).click();

  await dialog.getByRole('radio', { name: /delete immediately/i }).click();
  await dialog.locator('#confirm-box').click();
  return dialog;
}

test.use({ serviceWorkers: 'block', acceptDownloads: true });

test('signed browser Settings DSAR export and immediate Edge account deletion cascade cleanly', async ({
  page,
}) => {
  test.setTimeout(90_000);
  const cfg = discoverLocalSupabaseConfig();
  const authPort = Number(new URL(cfg.supabaseUrl).port);
  // 56321 is the throwaway scratch stack of run_settings_account_deletion.sh (loopback-only, checked above).
  if (![54321, 55321, 56321].includes(authPort)) {
    throw new Error(`Refusing non-local Supabase Auth port ${authPort}.`);
  }
  const backendUrl = requireLoopbackOrigin(
    process.env.SETTINGS_DELETION_BACKEND_URL ?? process.env.VITE_BACKEND_URL,
    'SETTINGS_DELETION_BACKEND_URL',
  );
  const edgeOrigin = process.env.SETTINGS_DELETION_EDGE_URL
    ? requireLoopbackOrigin(process.env.SETTINGS_DELETION_EDGE_URL, 'SETTINGS_DELETION_EDGE_URL')
    : null;

  // Verify local Python backend health before mutating fixtures.
  const health = await page.request.get(`${backendUrl}/api/health`);
  expect(health.ok(), 'Disposable Python backend must be healthy').toBe(true);

  if (edgeOrigin) {
    // When Edge Functions run via standalone `deno serve` on a separate loopback
    // port, forward browser function calls without mocking responses.
    await page.route(`${cfg.supabaseUrl}/functions/v1/*`, async (route) => {
      const req = route.request();
      const fnName = new URL(req.url()).pathname.split('/').pop() ?? '';
      const response = await route.fetch({ url: `${edgeOrigin}/${fnName}` });
      await route.fulfill({ response });
    });
  }

  const owner = await createSyntheticUser(cfg, 'settings-del-owner');
  const other = await createSyntheticUser(cfg, 'settings-del-other');
  await mirrorUserIntoBackendDb(backendUrl, owner.id);
  await grantMemoryConsent(cfg, owner.id);
  await grantMemoryConsent(cfg, other.id);
  // Real backend stores must hold the owner's data BEFORE deletion, or "now empty" proves nothing.
  await seedBackendStores(backendUrl, owner.id);
  const seeded = await backendResidue(backendUrl, owner.id);
  expect(seeded.qdrant, 'Qdrant memory point seeded').toBeGreaterThan(0);
  expect(seeded.memgraph, 'Memgraph memory nodes seeded').toBeGreaterThan(0);
  expect(seeded.redis, 'Redis ephemeral memory seeded').toBeGreaterThan(0);
  expect(seeded.postgres.guru_memories, 'backend Postgres memory row seeded').toBeGreaterThan(0);
  expect(seeded.postgres.guru_core_memory, 'backend Postgres core-memory row seeded').toBeGreaterThan(0);
  expect(seeded.jsonl_files_with_user_id, 'JSONL compliance log holds the raw user id').toBeGreaterThan(0);
  expect(seeded.receipts).toEqual([]);
  const runSuffix = randomUUID().replace(/-/g, '').slice(0, 10);
  const ownerMemoryStatement = `Owner private reflection ${runSuffix}`;
  const otherMemoryStatement = `Other private reflection ${runSuffix}`;
  let ownerAssistantId = '';
  let otherAssistantId = '';
  let curatedAssistantId = '';

  try {
    const ownerToken = await signInToken(cfg, owner.email, owner.password);

    await adminInsert(
      cfg,
      'user_profiles',
      {
        user_id: owner.id,
        tenant_id: 'oneness',
        preferred_language: 'en',
        spiritual_level: 'seeker', created_at: nowEpochSeconds(), updated_at: nowEpochSeconds(),
      },
      'user_id',
    );
    await adminInsert(
      cfg,
      'user_profiles',
      {
        user_id: other.id,
        tenant_id: 'oneness',
        preferred_language: 'hi',
        spiritual_level: 'beginner', created_at: nowEpochSeconds(), updated_at: nowEpochSeconds(),
      },
      'user_id',
    );

    const ownerSessionId = randomUUID();
    const otherSessionId = randomUUID();
    await adminInsert(cfg, 'meditation_sessions', {
      id: ownerSessionId,
      user_id: owner.id,
      duration_seconds: 120,
      breath_cycles: 8,
      completed: true,
    });
    await adminInsert(cfg, 'meditation_sessions', {
      id: otherSessionId,
      user_id: other.id,
      duration_seconds: 240,
      breath_cycles: 12,
      completed: true,
    });

    await adminInsert(cfg, 'notes', {
      id: randomUUID(),
      user_id: owner.id,
      title: `Owner note ${runSuffix}`,
      body: 'Owner reflection note',
    });
    await adminInsert(cfg, 'notes', {
      id: randomUUID(),
      user_id: other.id,
      title: `Other note ${runSuffix}`,
      body: 'Other reflection note',
    });

    await adminInsert(cfg, 'canonical_memories', {
      id: randomUUID(),
      user_id: owner.id,
      tenant_id: 'oneness',
      memory_type: 'REFLECTION',
      statement: ownerMemoryStatement,
      extraction_method: 'user_explicit',
      status: 'active',
    });
    await adminInsert(cfg, 'canonical_memories', {
      id: randomUUID(),
      user_id: other.id,
      tenant_id: 'oneness',
      memory_type: 'REFLECTION',
      statement: otherMemoryStatement,
      extraction_method: 'user_explicit',
      status: 'active',
    });

    // Seed owned, foreign-owned, and historical NULL-owner assistants.
    const ownerAssistant = await adminInsert(cfg, 'assistants', {
      slug: `owner-assistant-${runSuffix}`,
      name: `Owner Assistant ${runSuffix}`,
      visibility: 'private',
      created_by: owner.id,
    });
    ownerAssistantId = String(ownerAssistant.id);

    const otherAssistant = await adminInsert(cfg, 'assistants', {
      slug: `other-assistant-${runSuffix}`,
      name: `Other Assistant ${runSuffix}`,
      visibility: 'private',
      created_by: other.id,
    });
    otherAssistantId = String(otherAssistant.id);

    const curatedAssistant = await adminInsert(cfg, 'assistants', {
      slug: `curated-assistant-${runSuffix}`,
      name: `Curated Null Owner ${runSuffix}`,
      visibility: 'public',
      created_by: null,
    });
    curatedAssistantId = String(curatedAssistant.id);

    await adminInsert(cfg, 'assistant_access', {
      user_id: owner.id,
      assistant_id: otherAssistantId,
      granted_via: 'e2e_fixture',
    });

    await signInViaAuthUI(page, owner.email, owner.password);
    await page.goto('/profile?tab=settings');
    await dismissSafetyDisclaimer(page);
    await dismissCookieBanner(page);

    // 1. Signed browser Settings DSAR cloud export.
    const exportButton = page.getByRole('button', { name: /export cloud data/i });
    await expect(exportButton).toBeVisible({ timeout: 10_000 });

    const [download, exportResponse] = await Promise.all([
      page.waitForEvent('download'),
      page.waitForResponse(
        (res) =>
          res.url().includes('/functions/v1/export-my-data') &&
          res.request().method() === 'POST',
      ),
      exportButton.click(),
    ]);

    expect(exportResponse.status()).toBe(200);
    expect(exportResponse.headers()['cache-control']?.toLowerCase()).toBe('private, no-store');

    const downloadPath = await download.path();
    expect(downloadPath).toBeTruthy();
    const exported = JSON.parse(await readFile(downloadPath!, 'utf8')) as {
      export_complete?: boolean;
      section_counts_match?: boolean;
      section_completeness?: Record<string, unknown>;
      user?: { id?: string; email?: string };
      user_profiles?: Array<{ user_id?: string }>;
      canonical_memories?: Array<{ statement?: string }>;
      meditation_sessions?: Array<{ id?: string }>;
      assistants?: Array<{ id?: string; created_by?: string | null }>;
      assistant_access?: Array<{ user_id?: string; assistant_id?: string }>;
    };

    expect(exported.user).toEqual({ id: owner.id, email: owner.email });
    expect(
      exported.section_counts_match,
      `queried section counts must match; sections: ${JSON.stringify(exported.section_completeness)}`,
    ).toBe(true);
    expect(exported.export_complete).toBe(false);
    expect(exported.user_profiles?.some((row) => row.user_id === owner.id)).toBe(true);
    expect(exported.canonical_memories?.some((m) => m.statement === ownerMemoryStatement)).toBe(
      true,
    );
    expect(exported.canonical_memories?.some((m) => m.statement === otherMemoryStatement)).toBe(
      false,
    );
    expect(exported.meditation_sessions?.some((s) => s.id === ownerSessionId)).toBe(true);
    expect(exported.meditation_sessions?.some((s) => s.id === otherSessionId)).toBe(false);
    expect(exported.assistants?.map((a) => a.id)).toContain(ownerAssistantId);
    expect(exported.assistants?.map((a) => a.id)).not.toContain(otherAssistantId);
    expect(exported.assistants?.map((a) => a.id)).not.toContain(curatedAssistantId);
    expect(
      exported.assistant_access?.some(
        (a) => a.user_id === owner.id && a.assistant_id === otherAssistantId,
      ),
    ).toBe(true);

    // 2. Signed browser Settings immediate account deletion via CancelFlow + Edge delete-my-account.
    const dialog = await openImmediateDeleteDialog(page);

    const [deleteResponse] = await Promise.all([
      page.waitForResponse(
        (res) =>
          res.url().includes('/functions/v1/delete-my-account') &&
          res.request().method() === 'POST',
      ),
      dialog.getByRole('button', { name: /permanently delete/i }).click(),
    ]);

    expect(deleteResponse.status()).toBe(200);
    expect(await deleteResponse.json()).toEqual({ ok: true });
    await page.waitForURL((url) => url.pathname === '/', { timeout: 15_000 });

    const storageKey = `sb-${new URL(cfg.supabaseUrl).hostname.split('.')[0]}-auth-token`;
    const remainingToken = await page.evaluate((key) => localStorage.getItem(key), storageKey);
    expect(remainingToken).toBeNull();

    // 3. Post-deletion Auth, PostgREST, and historical assistant ownership verification.
    const adminOwnerLookup = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${owner.id}`, {
      headers: adminHeaders(cfg),
    });
    expect(adminOwnerLookup.status).toBe(404);

    const staleAuthCheck = await fetch(`${cfg.supabaseUrl}/auth/v1/user`, {
      headers: { apikey: cfg.anonKey, Authorization: `Bearer ${ownerToken}` },
    });
    expect([401, 403, 404]).toContain(staleAuthCheck.status);

    expect(await adminSelect(cfg, 'profiles', { id: `eq.${owner.id}` })).toEqual([]);
    expect(await adminSelect(cfg, 'user_profiles', { user_id: `eq.${owner.id}` })).toEqual([]);
    expect(await adminSelect(cfg, 'canonical_memories', { user_id: `eq.${owner.id}` })).toEqual(
      [],
    );
    expect(await adminSelect(cfg, 'meditation_sessions', { user_id: `eq.${owner.id}` })).toEqual(
      [],
    );
    expect(await adminSelect(cfg, 'notes', { user_id: `eq.${owner.id}` })).toEqual([]);
    expect(await adminSelect(cfg, 'assistant_access', { user_id: `eq.${owner.id}` })).toEqual([]);
    expect(await adminSelect(cfg, 'assistants', { created_by: `eq.${owner.id}` })).toEqual([]);
    expect(await adminSelect(cfg, 'assistants', { id: `eq.${ownerAssistantId}` })).toEqual([]);

    // 3b. The REAL backend purge (reached through the real Edge handler) emptied every
    // backend store and wrote a completed deletion receipt (read from the stores directly).
    const after = await backendResidue(backendUrl, owner.id);
    expect(after.qdrant, 'Qdrant memory points removed').toBe(0);
    expect(after.memgraph, 'Memgraph memory nodes removed').toBe(0);
    expect(after.redis, 'Redis ephemeral memory removed').toBe(0);
    expect(after.postgres, 'backend Postgres memory rows removed').toEqual({ guru_memories: 0, guru_core_memory: 0 });
    expect(after.jsonl_files_with_user_id, 'JSONL compliance logs scrubbed of the raw user id').toBe(0);
    expect(after.receipts).toHaveLength(1);
    expect(after.receipts[0].status).toBe('completed');

    // Control account + historical NULL-owner curated assistant must remain intact.
    const otherProfileRows = await adminSelect(cfg, 'user_profiles', {
      user_id: `eq.${other.id}`,
    });
    expect(otherProfileRows).toHaveLength(1);
    const otherMemories = await adminSelect(cfg, 'canonical_memories', {
      user_id: `eq.${other.id}`,
    });
    expect(otherMemories.some((m) => m.statement === otherMemoryStatement)).toBe(true);
    const survivingOtherAssistant = await adminSelect(cfg, 'assistants', {
      id: `eq.${otherAssistantId}`,
    });
    expect(survivingOtherAssistant).toHaveLength(1);
    const survivingCuratedAssistant = await adminSelect(cfg, 'assistants', {
      id: `eq.${curatedAssistantId}`,
    });
    expect(survivingCuratedAssistant).toHaveLength(1);
    expect(survivingCuratedAssistant[0].created_by).toBeNull();
  } finally {
    if (curatedAssistantId) {
      await adminDeleteByFilter(cfg, 'assistants', { id: `eq.${curatedAssistantId}` });
    }
    if (otherAssistantId) {
      await adminDeleteByFilter(cfg, 'assistants', { id: `eq.${otherAssistantId}` });
    }
    if (ownerAssistantId) {
      await adminDeleteByFilter(cfg, 'assistants', { id: `eq.${ownerAssistantId}` });
    }
    await adminDeleteByFilter(cfg, 'canonical_memories', { user_id: `eq.${other.id}` });
    await adminDeleteByFilter(cfg, 'notes', { user_id: `eq.${other.id}` });
    await adminDeleteByFilter(cfg, 'meditation_sessions', { user_id: `eq.${other.id}` });
    await adminDeleteUser(cfg, owner.id);
    await adminDeleteUser(cfg, other.id);
  }
});

test('failed Edge deletion keeps the account, shows the error with retry, and the retry then deletes it', async ({
  page,
}) => {
  test.setTimeout(90_000);
  const cfg = discoverLocalSupabaseConfig();
  const backendUrl = requireLoopbackOrigin(
    process.env.SETTINGS_DELETION_BACKEND_URL ?? process.env.VITE_BACKEND_URL,
    'SETTINGS_DELETION_BACKEND_URL',
  );
  // The fault switch lives on the loopback Edge runner, so this path needs it.
  const edgeOrigin = requireLoopbackOrigin(
    process.env.SETTINGS_DELETION_EDGE_URL,
    'SETTINGS_DELETION_EDGE_URL',
  );
  expect((await page.request.get(`${backendUrl}/api/health`)).ok()).toBe(true);
  await page.route(`${cfg.supabaseUrl}/functions/v1/*`, async (route) => {
    const fnName = new URL(route.request().url()).pathname.split('/').pop() ?? '';
    await route.fulfill({ response: await route.fetch({ url: `${edgeOrigin}/${fnName}` }) });
  });

  const owner = await createSyntheticUser(cfg, 'settings-del-retry');
  try {
    await mirrorUserIntoBackendDb(backendUrl, owner.id);
    await grantMemoryConsent(cfg, owner.id);
    await adminInsert(
      cfg,
      'user_profiles',
      { user_id: owner.id, tenant_id: 'oneness', preferred_language: 'en', spiritual_level: 'seeker', created_at: nowEpochSeconds(), updated_at: nowEpochSeconds() },
      'user_id',
    );
    await signInViaAuthUI(page, owner.email, owner.password);
    await page.goto('/profile?tab=settings');
    await dismissSafetyDisclaimer(page);
    await dismissCookieBanner(page);

    // Make the real handler's backend memory purge fail (refused connection): the
    // account must survive because erasure was not confirmed.
    expect((await fetch(`${edgeOrigin}/__backend-down`)).ok).toBe(true);
    const dialog = await openImmediateDeleteDialog(page);
    const [failed] = await Promise.all([
      page.waitForResponse(
        (res) =>
          res.url().includes('/functions/v1/delete-my-account') &&
          res.request().method() === 'POST',
      ),
      dialog.getByRole('button', { name: /permanently delete/i }).click(),
    ]);
    expect(failed.status()).toBe(500);
    await expect(dialog.getByTestId('cancel-flow-error')).toBeVisible();
    await expect(dialog.getByRole('button', { name: /permanently delete/i })).toBeEnabled();
    const stillThere = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${owner.id}`, {
      headers: adminHeaders(cfg),
    });
    expect(stillThere.status, 'account must survive a failed purge').toBe(200);
    expect(await adminSelect(cfg, 'user_profiles', { user_id: `eq.${owner.id}` })).toHaveLength(1);

    // Retry through the same dialog once the backend is reachable again.
    expect((await fetch(`${edgeOrigin}/__backend-up`)).ok).toBe(true);
    const [retried] = await Promise.all([
      page.waitForResponse(
        (res) =>
          res.url().includes('/functions/v1/delete-my-account') &&
          res.request().method() === 'POST',
      ),
      dialog.getByRole('button', { name: /permanently delete/i }).click(),
    ]);
    expect(retried.status()).toBe(200);
    await page.waitForURL((url) => url.pathname === '/', { timeout: 15_000 });
    const gone = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${owner.id}`, {
      headers: adminHeaders(cfg),
    });
    expect(gone.status).toBe(404);
    expect(await adminSelect(cfg, 'user_profiles', { user_id: `eq.${owner.id}` })).toEqual([]);
  } finally {
    await fetch(`${edgeOrigin}/__backend-up`).catch(() => undefined);
    await adminDeleteUser(cfg, owner.id);
  }
});
