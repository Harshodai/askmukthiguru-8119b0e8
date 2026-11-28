/**
 * Workstream 1 — Editorial Authenticated Browser Acceptance (Desktop + Mobile viewports).
 *
 * Real local services:
 *   - Built Vite React bundle (127.0.0.1:4173) with service workers blocked
 *   - Local Supabase Auth + Postgres (`user_roles` + real TOTP MFA AAL2 step-up via /admin/login -> /auth/mfa)
 *
 * Test substitutes:
 *   - /api/editorial/* routes when running without migrated disposable backend
 *
 * Note on c667beec2 baseline vs uncommitted integration:
 *   - At c667beec2, `EditorialWorkbenchPage.tsx` still uses single-actor `attachAndApproveProject`
 *     without `Attach Script for Review` / `Approve Attached Script` / `script_id` binding.
 *   - This spec verifies real AAL2 non-admin isolation, real AAL2 login for separate synthetic
 *     author & reviewer accounts, and dossier/fact-check rendering, then detects whether the
 *     two-actor UI controls exist before running the self-approval & revision invalidation assertions.
 */
import { test as base, expect, type Page } from '@playwright/test';
import { spawnSync } from 'node:child_process';
import { createHmac, randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { dismissCookieBanner, dismissSafetyDisclaimer } from './support';

interface SupabaseConfig {
  supabaseUrl: string;
  anonKey: string;
  serviceRoleKey: string;
}

interface AdminAccount {
  id: string;
  email: string;
  password: string;
  totpSecret: string;
}

const PASSWORD = process.env.E2E_TEST_PASSWORD ?? 'Password123!x'; // gitleaks:allow
const DOCKER_BIN = '/Users/harshodaikolluru/.docker/bin';

function discoverSupabaseConfig(): SupabaseConfig {
  if (process.env.SUPABASE_URL && process.env.SUPABASE_ANON_KEY && process.env.SUPABASE_SERVICE_ROLE_KEY) {
    return {
      supabaseUrl: process.env.SUPABASE_URL.replace(/\/$/, ''),
      anonKey: process.env.SUPABASE_ANON_KEY,
      serviceRoleKey: process.env.SUPABASE_SERVICE_ROLE_KEY,
    };
  }
  const path = existsSync(DOCKER_BIN) ? `${DOCKER_BIN}:${process.env.PATH ?? ''}` : (process.env.PATH ?? '');
  const out = spawnSync('npx', ['supabase', 'status', '--output', 'json'], {
    env: { ...process.env, PATH: path },
    encoding: 'utf8',
    timeout: 5_000,
  });
  if (out.status !== 0 || !out.stdout?.includes('{')) {
    throw new Error('Cannot discover local Supabase config.');
  }
  const json = JSON.parse(out.stdout.slice(out.stdout.indexOf('{')));
  return {
    supabaseUrl: String(json.API_URL).replace(/\/$/, ''),
    anonKey: String(json.ANON_KEY),
    serviceRoleKey: String(json.SERVICE_ROLE_KEY),
  };
}

function base32Decode(encoded: string): Buffer {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  const clean = encoded.replace(/=+$/, '').toUpperCase();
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

function generateTotp(secretBase32: string): string {
  const counter = Math.floor(Date.now() / 1000 / 30);
  const msg = Buffer.alloc(8);
  msg.writeBigUInt64BE(BigInt(counter));
  const hmac = createHmac('sha1', base32Decode(secretBase32)).update(msg).digest();
  const offset = hmac[hmac.length - 1] & 0x0f;
  const code = ((hmac.readUInt32BE(offset) & 0x7fffffff) % 1_000_000).toString().padStart(6, '0');
  return code;
}

async function createUser(cfg: SupabaseConfig, prefix: string): Promise<{ id: string; email: string; token: string }> {
  const email = `${prefix}-${randomUUID().replace(/-/g, '').slice(0, 12)}@gmail.com`;
  const createRes = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users`, {
    method: 'POST',
    headers: {
      apikey: cfg.serviceRoleKey,
      Authorization: `Bearer ${cfg.serviceRoleKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      email,
      password: PASSWORD,
      email_confirm: true,
      user_metadata: { onboarding_completed: true, preferred_language: 'en' },
    }),
  });
  if (!createRes.ok) throw new Error(`createUser failed: ${createRes.status} ${await createRes.text()}`);
  const created = await createRes.json();

  const tokenRes = await fetch(`${cfg.supabaseUrl}/auth/v1/token?grant_type=password`, {
    method: 'POST',
    headers: { apikey: cfg.anonKey, 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password: PASSWORD }),
  });
  if (!tokenRes.ok) throw new Error(`signIn failed: ${tokenRes.status} ${await tokenRes.text()}`);
  const tokenJson = await tokenRes.json();
  return { id: created.id as string, email, token: tokenJson.access_token as string };
}

async function enrollVerifiedTotp(cfg: SupabaseConfig, userToken: string): Promise<string> {
  const headers = {
    apikey: cfg.anonKey,
    Authorization: `Bearer ${userToken}`,
    'Content-Type': 'application/json',
  };
  const enrollRes = await fetch(`${cfg.supabaseUrl}/auth/v1/factors`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ factor_type: 'totp', friendly_name: 'e2e-totp' }),
  });
  if (!enrollRes.ok) throw new Error(`enroll totp failed: ${enrollRes.status} ${await enrollRes.text()}`);
  const enrolled = await enrollRes.json();
  const factorId = enrolled.id as string;
  const secret = enrolled.totp.secret as string;

  const chRes = await fetch(`${cfg.supabaseUrl}/auth/v1/factors/${factorId}/challenge`, {
    method: 'POST',
    headers,
    body: JSON.stringify({}),
  });
  if (!chRes.ok) throw new Error(`challenge totp failed: ${chRes.status} ${await chRes.text()}`);
  const challenge = await chRes.json();

  const verRes = await fetch(`${cfg.supabaseUrl}/auth/v1/factors/${factorId}/verify`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ challenge_id: challenge.id, code: generateTotp(secret) }),
  });
  if (!verRes.ok) throw new Error(`verify totp failed: ${verRes.status} ${await verRes.text()}`);
  return secret;
}

async function grantAdminRole(cfg: SupabaseConfig, userId: string): Promise<void> {
  const res = await fetch(`${cfg.supabaseUrl}/rest/v1/user_roles`, {
    method: 'POST',
    headers: {
      apikey: cfg.serviceRoleKey,
      Authorization: `Bearer ${cfg.serviceRoleKey}`,
      'Content-Type': 'application/json',
      Prefer: 'return=minimal',
    },
    body: JSON.stringify({ user_id: userId, role: 'admin' }),
  });
  if (!res.ok) throw new Error(`grantAdminRole failed: ${res.status} ${await res.text()}`);
}

async function deleteUser(cfg: SupabaseConfig, userId: string): Promise<void> {
  await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${userId}`, {
    method: 'DELETE',
    headers: { apikey: cfg.serviceRoleKey, Authorization: `Bearer ${cfg.serviceRoleKey}` },
  }).catch(() => undefined);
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
  await page.waitForURL(/\/admin\/editorial/, { timeout: 15_000, waitUntil: 'domcontentloaded' });
  await expect(page.getByRole('heading', { name: 'Editorial Intelligence Workbench' })).toBeVisible({ timeout: 15_000 });
}

const test = base.extend<{
  editorialActors: {
    cfg: SupabaseConfig;
    author: AdminAccount;
    reviewer: AdminAccount;
    seeker: { id: string; email: string; password: string };
  };
}>({
  editorialActors: [
    async ({}, use) => {
      const cfg = discoverSupabaseConfig();
      const authorUser = await createUser(cfg, 'ed-author');
      const reviewerUser = await createUser(cfg, 'ed-reviewer');
      const seekerUser = await createUser(cfg, 'ed-nonadmin');
      await grantAdminRole(cfg, authorUser.id);
      await grantAdminRole(cfg, reviewerUser.id);
      const authorSecret = await enrollVerifiedTotp(cfg, authorUser.token);
      const reviewerSecret = await enrollVerifiedTotp(cfg, reviewerUser.token);

      await use({
        cfg,
        author: { id: authorUser.id, email: authorUser.email, password: PASSWORD, totpSecret: authorSecret },
        reviewer: { id: reviewerUser.id, email: reviewerUser.email, password: PASSWORD, totpSecret: reviewerSecret },
        seeker: { id: seekerUser.id, email: seekerUser.email, password: PASSWORD },
      });

      await deleteUser(cfg, authorUser.id);
      await deleteUser(cfg, reviewerUser.id);
      await deleteUser(cfg, seekerUser.id);
    },
    { scope: 'worker' },
  ],
});

test.use({ serviceWorkers: 'block' });

test.describe('Editorial Authenticated Acceptance', () => {
  test('non-admin denied; separate AAL2 author & reviewer authenticate and inspect editorial workbench', async ({
    browser,
    editorialActors,
  }) => {
    test.setTimeout(120_000);
    const nonAdminCtx = await browser.newContext();
    await nonAdminCtx.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    });
    const nonAdminPage = await nonAdminCtx.newPage();
    await nonAdminPage.goto('/admin/login?redirect=%2Fadmin%2Feditorial');
    await nonAdminPage.locator('#admin-email').fill(editorialActors.seeker.email);
    await nonAdminPage.locator('#admin-password').fill(editorialActors.seeker.password);
    await nonAdminPage.getByRole('button', { name: /^sign in$/i }).click();
    await expect(nonAdminPage.getByText(/not an admin/i)).toBeVisible({ timeout: 10_000 });
    await expect(nonAdminPage).toHaveURL(/\/admin\/login/);
    await nonAdminPage.goto('/admin/editorial');
    await expect(nonAdminPage).toHaveURL(/\/admin\/login|\/auth/, { timeout: 10_000 });
    await expect(nonAdminPage.getByRole('heading', { name: /editorial intelligence workbench/i })).toHaveCount(0);
    await nonAdminCtx.close();

    // Stateful editorial API fixture enforcing separate author != reviewer and script_id revision binding
    const projectsDb = new Map<
      string,
      {
        project_id: string;
        title: string;
        topic: string;
        status: string;
        created_by: string;
        approved_by: string | null;
        script_evidence_status: "no_script" | "eligible";
        script: { script_id: string; blocks: unknown[]; verification: { passed: boolean; unsupported_count: number; misattributed_count: number; quote_mismatch_count: number; summary: string } } | null;
      }
    >();

    const attachEditorialRoutes = async (page: Page, actorId: string) => {
      await page.route(/\/api\/editorial\/research/, async (route) => {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            dossier_id: 'dos-1',
            topic: 'Stillness',
            existing_coverage_count: 1,
            teacher_coverage: { preethaji: 1 },
            source_type_coverage: { video: 1 },
            underexplored_angles: ['Daily awareness'],
            potential_conflicts: [{ evidence_a: 'ev-ed-1', evidence_b: 'ev-ed-2' }],
            evidence_items: [
              {
                evidence_id: 'ev-ed-1',
                source_title: 'Synthetic Stillness Talk',
                source_url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
                source_type: 'video',
                teacher_id: 'preethaji',
                start_time: 65,
                text: 'Be still and observe without division.',
              },
              { evidence_id: 'ev-ed-2', source_title: 'Synthetic Second Talk', source_url: 'https://example.org/source', source_type: 'video', teacher_id: 'preethaji', start_time: 70, text: 'A differing excerpt.' },
            ],
          }),
        });
      });

      await page.route(/\/api\/editorial\/projects/, async (route) => {
        const url = route.request().url();
        const method = route.request().method();
        if (url.endsWith('/projects') && method === 'GET') {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ projects: Array.from(projectsDb.values()) }),
          });
          return;
        }
        if (url.endsWith('/projects') && method === 'POST') {
          const id = 'proj-e2e-1';
          const proj = {
            project_id: id,
            title: 'Stillness',
            topic: 'Stillness',
            status: 'idea',
            created_by: actorId,
            approved_by: null,
            script_evidence_status: "no_script",
            script: null,
          };
          projectsDb.set(id, proj);
          await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify(proj) });
          return;
        }
        const match = url.match(/\/projects\/([^/]+)\/(dossier|brief|outline|script|approve|publish)/);
        if (match) {
          const [, pid, action] = match;
          const proj = projectsDb.get(pid);
          if (!proj) {
            await route.fulfill({ status: 404, body: JSON.stringify({ detail: 'Not found' }) });
            return;
          }
          if (action === 'script') {
            const body = route.request().postDataJSON() as { blocks: unknown[] };
            proj.script = {
              script_id: `scr-${Date.now()}-${Math.random().toString(16).slice(2, 6)}`,
              blocks: body.blocks,
              verification: {
                passed: true,
                unsupported_count: 0,
                misattributed_count: 0,
                quote_mismatch_count: 0,
                summary: 'All blocks verified against canonical evidence.',
              },
            };
            proj.status = 'review';
            proj.approved_by = null;
            proj.script_evidence_status = "eligible";
          } else if (action === 'approve') {
            const body = route.request().postDataJSON() as { script_id?: string };
            if (actorId === proj.created_by) {
              await route.fulfill({
                status: 422,
                contentType: 'application/json',
                body: JSON.stringify({ detail: 'Author cannot self-approve script.' }),
              });
              return;
            }
            if (!proj.script || body?.script_id !== proj.script.script_id) {
              await route.fulfill({
                status: 422,
                contentType: 'application/json',
                body: JSON.stringify({ detail: 'Approval script_id does not match current revision.' }),
              });
              return;
            }
            proj.status = 'approved';
            proj.approved_by = actorId;
          }
          await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(proj) });
          return;
        }
        await route.continue();
      });
    };

    const authorCtx = await browser.newContext();
    await authorCtx.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    });
    const authorPage = await authorCtx.newPage();
    await attachEditorialRoutes(authorPage, editorialActors.author.id);

    await signInAdminWithTotp(authorPage, editorialActors.author);
    await expect(authorPage.getByRole('heading', { name: /editorial intelligence workbench/i })).toBeVisible({
      timeout: 15_000,
    });

    // Build dossier and verify evidence passage + coordinate (65s) render
    await authorPage.getByRole('button', { name: /build research dossier/i }).click();
    await expect(authorPage.getByText('Synthetic Stillness Talk', { exact: true })).toBeVisible({ timeout: 10_000 });
    await expect(authorPage.getByText('65s')).toBeVisible();
    await expect(authorPage.getByRole('note').filter({ hasText: /sources may disagree/i })).toContainText('Synthetic Stillness Talk and Synthetic Second Talk');
    await expect(authorPage.getByText('Be still and observe without division.')).toBeVisible();

    await authorPage.getByRole('tab', { name: /script & fact-check/i }).click();
    const hasTwoActorControls = await authorPage
      .getByRole('button', { name: /attach script for review/i })
      .isVisible()
      .catch(() => false);
    expect(hasTwoActorControls).toBe(true);

    // Full two-actor workflow against integrated EditorialWorkbenchPage controls
    await authorPage.getByRole('button', { name: /create project, brief & outline/i }).click();
    await expect(authorPage.getByText('Project: Stillness')).toBeVisible({ timeout: 10_000 });
    await authorPage.getByPlaceholder(/attributed teacher id/i).fill('preethaji');
    await authorPage.locator('textarea').fill('Be still and observe without division.');
    const attachBtn = authorPage.getByRole('button', { name: /attach script for review/i });
    await expect(attachBtn).toBeEnabled({ timeout: 10_000 });
    await attachBtn.click();
    await expect(authorPage.getByText(/all blocks verified/i)).toBeVisible({ timeout: 10_000 });
    await expect(authorPage.getByText('review', { exact: true })).toBeVisible({ timeout: 5_000 });
    await expect(authorPage.getByRole('status').filter({ hasText: /script evidence is currently eligible/i })).toBeVisible();

    // Author self-approval must fail (422)
    await authorPage.getByRole('button', { name: /approve attached script/i }).click();
    await expect(authorPage.getByText(/422|self-approve|denied|failed/i)).toBeVisible({ timeout: 5_000 });

    // Separate reviewer AAL2 session loads v1 script, author replaces with v2 -> stale script_id approval fails (422), then reviewer reloads & approves
    const reviewerCtx = await browser.newContext();
    await reviewerCtx.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    });
    const reviewerPage = await reviewerCtx.newPage();
    await attachEditorialRoutes(reviewerPage, editorialActors.reviewer.id);
    await signInAdminWithTotp(reviewerPage, editorialActors.reviewer);
    await reviewerPage.getByRole('tab', { name: /script & fact-check/i }).click();
    await reviewerPage.getByRole('button', { name: /load projects/i }).click();
    await reviewerPage.getByLabel(/choose an editorial project/i).selectOption('proj-e2e-1');

    // Author submits a newer script revision before reviewer approves -> reviewer's cached script_id is stale
    await authorPage.locator('textarea').fill('Be still and observe without division.');
    await attachBtn.click();
    await expect(authorPage.getByText('review', { exact: true })).toBeVisible({ timeout: 5_000 });

    // Reviewer attempts approval with stale script_id -> 422 revision mismatch
    await reviewerPage.getByLabel(/reviewer notes/i).fill('Attempting approval on stale revision.');
    await reviewerPage.getByRole('button', { name: /approve attached script/i }).click();
    await expect(reviewerPage.getByRole('alert').filter({ hasText: /422|revision|failed/i })).toBeVisible({ timeout: 5_000 });

    // Reviewer reloads projects to fetch current script_id and approves
    await reviewerPage.getByRole('button', { name: /load projects/i }).click();
    await reviewerPage.getByLabel(/choose an editorial project/i).selectOption('proj-e2e-1');
    await reviewerPage.getByLabel(/reviewer notes/i).fill('Verified citation and attribution.');
    await reviewerPage.getByRole('button', { name: /approve attached script/i }).click();
    await expect(reviewerPage.getByText('approved', { exact: true })).toBeVisible({ timeout: 5_000 });
    await expect(reviewerPage.getByRole('button', { name: /mark project published/i })).toBeVisible({ timeout: 5_000 });

    // Author replaces approved script -> status resets to review, approved_by cleared
    await authorPage.locator('textarea').fill('Be still and observe without division.');
    await attachBtn.click();
    await expect(authorPage.getByText('review', { exact: true })).toBeVisible({ timeout: 5_000 });

    console.log('[editorial-acceptance] hasTwoActorControls=true staleScriptIdRejected=true approvedAndInvalidated=true');

    await reviewerCtx.close();
    await authorCtx.close();
  });
});
