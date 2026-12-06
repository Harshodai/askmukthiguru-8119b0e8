/**
 * Shared fixtures for the live editorial browser-to-worker specs (extracted unchanged from
 * editorial-live-worker.spec.ts so the idle-withdrawal spec uses the same real Auth/TOTP
 * admins and the same seeded-release withdrawal). Requires run_editorial_live_e2e.sh.
 */
import { test as base, expect, type Page } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { createHmac } from 'node:crypto';
import {
  discoverLocalSupabaseConfig,
  dismissCookieBanner,
  dismissSafetyDisclaimer,
  type SupabaseConfig,
} from './support';

const PASSWORD = 'EditorialLiveUser!2026';

export interface AdminAccount {
  id: string;
  email: string;
  password: string;
  totpSecret: string;
}

export interface SeedManifest {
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

export async function signInAdminWithTotp(page: Page, account: AdminAccount): Promise<void> {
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

export function withdrawSeededRelease(releaseId: string, reason: string): void {
  const project = process.env.EDITORIAL_LIVE_PROJECT;
  const composeFile = process.env.EDITORIAL_LIVE_COMPOSE_FILE;
  if (!project || !composeFile) {
    throw new Error('EDITORIAL_LIVE_PROJECT and EDITORIAL_LIVE_COMPOSE_FILE must be set');
  }
  execFileSync(
    'docker',
    [
      'compose',
      '--project-name',
      project,
      '--env-file',
      '/dev/null',
      '-f',
      composeFile,
      'exec',
      '-T',
      'editorial-api',
      'python',
      '/workspace/backend/tests/integration/seed_editorial_live.py',
      'withdraw',
      '--release-id',
      releaseId,
      '--reason',
      reason,
    ],
    { encoding: 'utf8', stdio: 'pipe' },
  );
}

export const test = base.extend<{
  liveFixtures: {
    cfg: SupabaseConfig;
    seed: SeedManifest;
    seeker: { id: string; email: string; password: string };
    author: AdminAccount;
    reviewer: AdminAccount;
  };
}>({
  liveFixtures: [
    async ({}, use) => {
      const seedRaw = process.env.EDITORIAL_LIVE_SEED_JSON;
      if (!seedRaw) {
        throw new Error('EDITORIAL_LIVE_SEED_JSON env var is required (run via run_editorial_live_e2e.sh)');
      }
      const seed = JSON.parse(seedRaw) as SeedManifest;
      const cfg = discoverLocalSupabaseConfig();
      if (!/^http:\/\/(127\.0\.0\.1|localhost):[0-9]+$/.test(cfg.supabaseUrl)) {
        throw new Error('Editorial acceptance requires loopback Supabase Auth');
      }
      const createdIds: string[] = [];

      try {
        const seekerUser = await createUser(cfg, 'live-ed-seeker', createdIds);
        const authorUser = await createUser(cfg, 'live-ed-author', createdIds);
        const reviewerUser = await createUser(cfg, 'live-ed-reviewer', createdIds);
        await grantAdminRole(cfg, authorUser.id);
        await grantAdminRole(cfg, reviewerUser.id);
        const authorSecret = await enrollVerifiedTotp(cfg, authorUser.token);
        const reviewerSecret = await enrollVerifiedTotp(cfg, reviewerUser.token);
        await use({
          cfg,
          seed,
          seeker: { id: seekerUser.id, email: seekerUser.email, password: PASSWORD },
          author: { id: authorUser.id, email: authorUser.email, password: PASSWORD, totpSecret: authorSecret },
          reviewer: { id: reviewerUser.id, email: reviewerUser.email, password: PASSWORD, totpSecret: reviewerSecret },
        });
      } finally {
        const cleanup = await Promise.allSettled(createdIds.map((id) => deleteUser(cfg, id)));
        expect(cleanup.filter((entry) => entry.status === 'rejected')).toEqual([]);
      }
    },
    { scope: 'test' },
  ],
});
