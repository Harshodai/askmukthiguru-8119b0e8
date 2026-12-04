import { test as base, expect, type Page } from '@playwright/test';
import { createHmac } from 'node:crypto';
import {
  dismissCookieBanner,
  dismissSafetyDisclaimer,
  type SupabaseConfig,
} from './support';

const PASSWORD = 'EditorialLiveUser!2026';

interface AdminAccount {
  id: string;
  email: string;
  password: string;
  totpSecret: string;
}

interface SeedManifest {
  tenant_id: string;
  corpus_id: string;
  collection: string;
  evidence_a: {
    evidence_id: string;
    source_id: string;
    release_id: string;
    asset_sha256: string;
    title: string;
    text: string;
  };
  evidence_b: {
    evidence_id: string;
    source_id: string;
    release_id: string;
    asset_sha256: string;
    title: string;
    text: string;
  };
}

function base32Decode(encoded: string): Buffer {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  const clean = encoded.replace(/=+$/g, '').toUpperCase().replace(/[^A-Z2-7]/g, '');
  let bits = 0;
  let value = 0;
  const bytes: number[] = [];
  for (const ch of clean) {
    const idx = alphabet.indexOf(ch);
    if (idx === -1) continue;
    value = (value << 5) | idx;
    bits += 5;
    if (bits >= 8) {
      bytes.push((value >>> (bits - 8)) & 0xff);
      bits -= 8;
    }
  }
  return Buffer.from(bytes);
}

function generateTotp(secretBase32: string, stepOffset = 0): string {
  const key = base32Decode(secretBase32);
  const counter = Math.floor(Date.now() / 1000 / 30) + stepOffset;
  const buf = Buffer.alloc(8);
  buf.writeBigUInt64BE(BigInt(counter));
  const digest = createHmac('sha1', key).update(buf).digest();
  const offset = digest[digest.length - 1] & 0x0f;
  const code =
    (((digest[offset] & 0x7f) << 24) |
      ((digest[offset + 1] & 0xff) << 16) |
      ((digest[offset + 2] & 0xff) << 8) |
      (digest[offset + 3] & 0xff)) %
    1_000_000;
  return code.toString().padStart(6, '0');
}

async function createUser(
  cfg: SupabaseConfig,
  prefix: string,
  createdIds: string[],
): Promise<{ id: string; email: string; token: string }> {
  const email = `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}@gmail.com`;
  const createRes = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      apikey: cfg.serviceRoleKey,
      Authorization: `Bearer ${cfg.serviceRoleKey}`,
    },
    body: JSON.stringify({ email, password: PASSWORD, email_confirm: true }),
  });
  if (!createRes.ok) {
    throw new Error(`createUser failed: ${createRes.status} ${await createRes.text()}`);
  }
  const user = await createRes.json();
  createdIds.push(user.id);

  const tokenRes = await fetch(`${cfg.supabaseUrl}/auth/v1/token?grant_type=password`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', apikey: cfg.anonKey },
    body: JSON.stringify({ email, password: PASSWORD }),
  });
  if (!tokenRes.ok) {
    throw new Error(`signIn failed: ${tokenRes.status} ${await tokenRes.text()}`);
  }
  const tokenJson = await tokenRes.json();
  return { id: user.id as string, email, token: tokenJson.access_token as string };
}

async function enrollVerifiedTotp(cfg: SupabaseConfig, userToken: string): Promise<string> {
  const headers = {
    'Content-Type': 'application/json',
    apikey: cfg.anonKey,
    Authorization: `Bearer ${userToken}`,
  };
  const enrollRes = await fetch(`${cfg.supabaseUrl}/auth/v1/factors`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ factor_type: 'totp', friendly_name: 'live-e2e-totp' }),
  });
  if (!enrollRes.ok) {
    throw new Error(`enroll totp failed: ${enrollRes.status} ${await enrollRes.text()}`);
  }
  const enrolled = await enrollRes.json();
  const factorId = enrolled.id as string;
  const secret = enrolled.totp.secret as string;

  const chRes = await fetch(`${cfg.supabaseUrl}/auth/v1/factors/${factorId}/challenge`, {
    method: 'POST',
    headers,
    body: JSON.stringify({}),
  });
  if (!chRes.ok) {
    throw new Error(`challenge totp failed: ${chRes.status} ${await chRes.text()}`);
  }
  const ch = await chRes.json();

  const verRes = await fetch(`${cfg.supabaseUrl}/auth/v1/factors/${factorId}/verify`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ factor_id: factorId, challenge_id: ch.id, code: generateTotp(secret) }),
  });
  if (!verRes.ok) {
    throw new Error(`verify totp failed: ${verRes.status} ${await verRes.text()}`);
  }
  return secret;
}

async function grantAdminRole(cfg: SupabaseConfig, userId: string): Promise<void> {
  const res = await fetch(`${cfg.supabaseUrl}/rest/v1/user_roles`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      apikey: cfg.serviceRoleKey,
      Authorization: `Bearer ${cfg.serviceRoleKey}`,
      Prefer: 'return=minimal',
    },
    body: JSON.stringify({ user_id: userId, role: 'admin' }),
  });
  if (!res.ok) {
    throw new Error(`grantAdminRole failed: ${res.status} ${await res.text()}`);
  }
}

async function deleteUser(cfg: SupabaseConfig, userId: string): Promise<void> {
  const response = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${userId}`, {
    method: 'DELETE',
    headers: {
      apikey: cfg.serviceRoleKey,
      Authorization: `Bearer ${cfg.serviceRoleKey}`,
    },
  });
  if (!response.ok) throw new Error(`Fixture user cleanup failed (${response.status})`);
}

async function cleanFixtureResources(tasks: Array<Promise<unknown>>): Promise<void> {
  const results = await Promise.allSettled(tasks);
  const failed = results.filter((result) => result.status === 'rejected').length;
  if (failed > 0) throw new Error(`Failed to clean up ${failed} local organization fixture resource(s)`);
}

async function signInAdminWithTotp(page: Page, account: AdminAccount): Promise<void> {
  await page.goto('/admin/login?redirect=%2Fadmin%2Feditorial');
  await dismissSafetyDisclaimer(page);
  await dismissCookieBanner(page);
  await page.locator('#admin-email').fill(account.email);
  await page.locator('#admin-password').fill(account.password);
  await page.getByRole('button', { name: /^sign in$/i }).click();

  await page.waitForURL(/\/auth\/mfa/, { timeout: 15_000 });
  await page.locator('#mfa-code').fill(generateTotp(account.totpSecret));
  await page.getByRole('button', { name: /verify/i }).click();
  await page.waitForURL(/\/admin(\/editorial)?/, { timeout: 15_000 });
  if (!page.url().includes('/admin/editorial')) {
    await page.goto('/admin/editorial');
    await page.waitForURL(/\/admin\/editorial/, { timeout: 15_000 });
  }
}


const test = base;
test.skip(process.env.ORG_BROWSER_DISPOSABLE !== '1', 'Disposable stack only');
test('organization selection enforces membership, foreign isolation and revocation', async ({ page }) => {
  const cfg: SupabaseConfig = {
    supabaseUrl: process.env.SUPABASE_URL || '', anonKey: process.env.SUPABASE_ANON_KEY || '',
    serviceRoleKey: process.env.SUPABASE_SERVICE_ROLE_KEY || '',
  };
  if (!/^http:\/\/127\.0\.0\.1:(54321|55321)$/.test(cfg.supabaseUrl) || !cfg.anonKey || !cfg.serviceRoleKey) throw new Error('Only local Auth on loopback port 54321 or 55321 is allowed');
  const api = 'http://127.0.0.1:55326';
  const users: string[] = [];
  try {
    const user = await createUser(cfg, 'org-workbench', users);
    await grantAdminRole(cfg, user.id);
    const totpSecret = await enrollVerifiedTotp(cfg, user.token);
    const seeded = await page.request.post(`${api}/__fixture/seed/${user.id}`, { headers: { 'X-Fixture-Key': 'disposable-org-browser-only' } });
    expect(seeded.ok(), `Fixture seed failed (${seeded.status()}): ${await seeded.text()}`).toBeTruthy();
    await signInAdminWithTotp(page, { ...user, password: PASSWORD, totpSecret });
    const discoveryRequest = page.waitForRequest((request) => request.url() === `${api}/api/organizations`);
    await page.getByRole('button', { name: /find organizations/i }).click();
    const bearer = (await (await discoveryRequest).allHeaders()).authorization;
    if (!bearer?.startsWith('Bearer ')) throw new Error('Browser did not send authenticated request');
    await expect(page.getByRole('option', { name: 'Synthetic Team A' })).toBeAttached();
    await expect(page.getByRole('option', { name: 'Synthetic Team B' })).toHaveCount(0);
    await page.getByLabel('Workspace').selectOption('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa');
    await page.getByRole('button', { name: /load projects/i }).click();
    await expect(page.getByRole('option', { name: /Synthetic Team A Project/ })).toBeAttached();
    await expect(page.getByRole('option', { name: /Synthetic Team B Project/ })).toHaveCount(0);
    await page.getByLabel(/choose an editorial project/i).selectOption('11111111-1111-4111-8111-111111111111');
    await expect(page.getByRole('heading', { name: 'Synthetic Team A Project' })).toBeVisible();
    const auth = { Authorization: bearer, 'X-Organization-ID': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' };
    const allowed = await page.request.get(`${api}/api/editorial/projects`, { headers: auth });
    expect(allowed.status()).toBe(200);
    expect(allowed.headers()['cache-control']).toContain('no-store');
    const foreignOrg = await page.request.get(`${api}/api/editorial/projects`, {
      headers: { ...auth, 'X-Organization-ID': 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb' },
    });
    expect(foreignOrg.status()).toBe(403);
    const foreignProject = await page.request.get(`${api}/api/editorial/projects/22222222-2222-4222-8222-222222222222`, { headers: auth });
    expect(foreignProject.status()).toBe(404);
    const revoked = await page.request.post(`${api}/__fixture/revoke/${user.id}`, { headers: { 'X-Fixture-Key': 'disposable-org-browser-only' } });
    expect(revoked.ok(), `Fixture revoke failed (${revoked.status()}): ${await revoked.text()}`).toBeTruthy();
    const denied = await page.request.get(`${api}/api/editorial/projects`, { headers: auth });
    expect(denied.status()).toBe(403);
    await page.getByRole('button', { name: /load projects/i }).click();
    await expect(page.getByRole('alert')).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Synthetic Team A Project' })).toHaveCount(0);
  } finally {
    await cleanFixtureResources(users.map((id) => deleteUser(cfg, id)));
  }
});

test('organization editor persists a project while read-only and revoked members cannot write', async ({ browser }) => {
  const cfg: SupabaseConfig = {
    supabaseUrl: process.env.SUPABASE_URL || '', anonKey: process.env.SUPABASE_ANON_KEY || '',
    serviceRoleKey: process.env.SUPABASE_SERVICE_ROLE_KEY || '',
  };
  if (!/^http:\/\/127\.0\.0\.1:(54321|55321)$/.test(cfg.supabaseUrl) || !cfg.anonKey || !cfg.serviceRoleKey) throw new Error('Only local Auth on loopback port 54321 or 55321 is allowed');
  const api = 'http://127.0.0.1:55326';
  const organization = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  const users: string[] = [];
  const contexts = [];
  try {
    const editor = await createUser(cfg, 'org-editor', users);
    const reader = await createUser(cfg, 'org-reader', users);
    for (const [user, canWrite] of [[editor, true], [reader, false]] as const) {
      await grantAdminRole(cfg, user.id);
      const response = await fetch(`${api}/__fixture/seed/${user.id}?can_write=${canWrite}`, {
        method: 'POST', headers: { 'X-Fixture-Key': 'disposable-org-browser-only' },
      });
      expect(response.ok, `Fixture seed failed (${response.status}): ${await response.text()}`).toBeTruthy();
    }
    const editorTotp = await enrollVerifiedTotp(cfg, editor.token);
    const readerTotp = await enrollVerifiedTotp(cfg, reader.token);
    const editorContext = await browser.newContext();
    const readerContext = await browser.newContext();
    contexts.push(editorContext, readerContext);
    const editorPage = await editorContext.newPage();
    const readerPage = await readerContext.newPage();
    await signInAdminWithTotp(editorPage, { ...editor, password: PASSWORD, totpSecret: editorTotp });
    await editorPage.getByRole('button', { name: /find organizations/i }).click();
    await editorPage.getByLabel('Workspace').selectOption(organization);
    const title = `Synthetic persisted project ${Date.now()}`;
    await editorPage.getByLabel('Project title').fill(title);
    const creation = editorPage.waitForResponse((response) => response.url() === `${api}/api/editorial/projects` && response.request().method() === 'POST');
    await editorPage.getByRole('button', { name: /^create project$/i }).click();
    const created = await creation;
    expect(created.status(), await created.text()).toBe(201);
    const editorBearer = (await created.request().allHeaders()).authorization;
    expect(editorBearer).toMatch(/^Bearer /);
    await expect(editorPage.getByRole('option', { name: new RegExp(title) })).toBeAttached();
    await editorPage.reload();
    await editorPage.getByRole('button', { name: /find organizations/i }).click();
    await editorPage.getByLabel('Workspace').selectOption(organization);
    await editorPage.getByRole('button', { name: /load projects/i }).click();
    await expect(editorPage.getByRole('option', { name: new RegExp(title) })).toBeAttached();

    await signInAdminWithTotp(readerPage, { ...reader, password: PASSWORD, totpSecret: readerTotp });
    const discovery = readerPage.waitForRequest((request) => request.url() === `${api}/api/organizations`);
    await readerPage.getByRole('button', { name: /find organizations/i }).click();
    const readerBearer = (await (await discovery).allHeaders()).authorization;
    expect(readerBearer).toMatch(/^Bearer /);
    await readerPage.getByLabel('Workspace').selectOption(organization);
    await expect(readerPage.getByLabel('Project title')).toHaveCount(0);
    await readerPage.getByRole('button', { name: /load projects/i }).click();
    await expect(readerPage.getByRole('option', { name: new RegExp(title) })).toBeAttached();
    const body = { title: 'Forbidden project', topic: 'Forbidden project' };
    const forbidden = await readerPage.request.post(`${api}/api/editorial/projects`, {
      headers: { Authorization: readerBearer!, 'X-Organization-ID': organization }, data: body,
    });
    expect(forbidden.status()).toBe(403);
    const revoke = await editorPage.request.post(`${api}/__fixture/revoke/${editor.id}`, { headers: { 'X-Fixture-Key': 'disposable-org-browser-only' } });
    expect(revoke.ok()).toBeTruthy();
    const revokedWrite = await editorPage.request.post(`${api}/api/editorial/projects`, {
      headers: { Authorization: editorBearer!, 'X-Organization-ID': organization }, data: body,
    });
    expect(revokedWrite.status()).toBe(403);
    await readerPage.getByRole('button', { name: /load projects/i }).click();
    await expect(readerPage.getByRole('option', { name: /Forbidden project/ })).toHaveCount(0);
  } finally {
    await cleanFixtureResources([
      ...contexts.map((context) => context.close()),
      ...users.map((id) => deleteUser(cfg, id)),
    ]);
  }
});
