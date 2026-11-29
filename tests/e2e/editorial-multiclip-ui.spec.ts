/**
 * Editorial Workbench Multi-Clip UI Acceptance (Desktop Chromium).
 *
 * Real local services:
 *   - Built Vite React bundle (127.0.0.1:4173) with service workers blocked
 *   - Local Supabase Auth + Postgres (`user_roles` + TOTP MFA AAL2 via /admin/login -> /auth/mfa)
 *
 * Test substitutes:
 *   - /api/editorial/projects/* endpoints verifying exact UI-to-API multi-clip payload & download flow
 */
import { test as base, expect, type Page } from '@playwright/test';
import { createHmac, randomUUID } from 'node:crypto';
import {
  dismissCookieBanner,
  dismissSafetyDisclaimer,
  discoverLocalSupabaseConfig,
  type SupabaseConfig,
} from './support';

interface AdminAccount {
  id: string;
  email: string;
  password: string;
  totpSecret: string;
  enrolledCounter: number;
}

const PASSWORD = process.env.E2E_TEST_PASSWORD ?? 'Password123!x'; // gitleaks:allow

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
  return ((hmac.readUInt32BE(offset) & 0x7fffffff) % 1_000_000).toString().padStart(6, '0');
}

async function createAdminAccount(cfg: SupabaseConfig): Promise<AdminAccount> {
  const email = `ed-mc-${randomUUID().replace(/-/g, '').slice(0, 12)}@gmail.com`;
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
  if (!createRes.ok) throw new Error(`createUser failed: ${createRes.status}`);
  const created = await createRes.json();
  const userId = created.id as string;

  await fetch(`${cfg.supabaseUrl}/rest/v1/user_roles`, {
    method: 'POST',
    headers: {
      apikey: cfg.serviceRoleKey,
      Authorization: `Bearer ${cfg.serviceRoleKey}`,
      'Content-Type': 'application/json',
      Prefer: 'return=minimal',
    },
    body: JSON.stringify({ user_id: userId, role: 'admin' }),
  });

  const tokenRes = await fetch(`${cfg.supabaseUrl}/auth/v1/token?grant_type=password`, {
    method: 'POST',
    headers: { apikey: cfg.anonKey, 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password: PASSWORD }),
  });
  const token = (await tokenRes.json()).access_token as string;
  const headers = {
    apikey: cfg.anonKey,
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
  };
  const enrolled = await (
    await fetch(`${cfg.supabaseUrl}/auth/v1/factors`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ factor_type: 'totp', friendly_name: 'mc-totp' }),
    })
  ).json();
  const factorId = enrolled.id as string;
  const secret = enrolled.totp.secret as string;
  const challenge = await (
    await fetch(`${cfg.supabaseUrl}/auth/v1/factors/${factorId}/challenge`, {
      method: 'POST',
      headers,
      body: JSON.stringify({}),
    })
  ).json();
  const enrolledCounter = Math.floor(Date.now() / 1000 / 30);
  await fetch(`${cfg.supabaseUrl}/auth/v1/factors/${factorId}/verify`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ challenge_id: challenge.id, code: generateTotp(secret) }),
  });
  return { id: userId, email, password: PASSWORD, totpSecret: secret, enrolledCounter };
}

async function deleteUser(cfg: SupabaseConfig, userId: string): Promise<void> {
  await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${userId}`, {
    method: 'DELETE',
    headers: { apikey: cfg.serviceRoleKey, Authorization: `Bearer ${cfg.serviceRoleKey}` },
  }).catch(() => undefined);
}

async function signInAdmin(page: Page, account: AdminAccount): Promise<void> {
  await page.goto('/admin/login?redirect=%2Fadmin%2Feditorial');
  await dismissSafetyDisclaimer(page);
  await dismissCookieBanner(page);
  await page.locator('#admin-email').fill(account.email);
  await page.locator('#admin-password').fill(account.password);
  await page.getByRole('button', { name: /^sign in$/i }).click();
  await page.waitForURL(/\/auth\/mfa/, { timeout: 15_000 });
  while (Math.floor(Date.now() / 1000 / 30) <= account.enrolledCounter) {
    await page.waitForTimeout(500);
  }
  await page.locator('#mfa-code').fill(generateTotp(account.totpSecret));
  await page.getByRole('button', { name: /verify/i }).click();
  await page.waitForURL(/\/admin\/editorial/, { timeout: 15_000 });
}

const test = base.extend<{ adminFixture: { cfg: SupabaseConfig; admin: AdminAccount } }>({
  adminFixture: [
    async ({}, use) => {
      const cfg = discoverLocalSupabaseConfig();
      const admin = await createAdminAccount(cfg);
      await use({ cfg, admin });
      await deleteUser(cfg, admin.id);
    },
    { scope: 'worker' },
  ],
});

test.use({ serviceWorkers: 'block' });

test.describe('Editorial Workbench Multi-Clip UI', () => {
  test('orders sequence blocks, sets ranges, queues multi-clip render, displays traceability, and downloads artifact', async ({
    context,
    adminFixture,
  }) => {
    test.setTimeout(90_000);
    await context.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    });
    const page = await context.newPage();

    const projectId = randomUUID();
    const initialScriptId = 'scr-multiclip-ui-1';
    const scriptId = 'scr-multiclip-ui-2';
    const jobId = randomUUID();
    const recordedRenderPayloads: Array<{ script_id: string; segments?: Array<{ evidence_id: string; start_time_ms?: number; end_time_ms?: number }> }> = [];
    let artifactDownloaded = false;
    let captionsDownloaded = false;
    let rendersList: Array<Record<string, unknown>> = [];

    let project = {
      project_id: projectId,
      title: 'Witness & Stillness Sequence',
      topic: 'Stillness',
      status: 'approved',
      approved_by: 'reviewer-1',
      script_evidence_status: 'eligible',
      script: {
        script_id: initialScriptId,
        blocks: [
          {
            block_id: 'b1',
            block_type: 'exact_quote',
            text: 'Observe without division and inner noise settles.',
            teacher_attributed: 'preethaji',
            evidence_ids: ['ev-mc-1'],
          },
        ],
        verification: {
          passed: true,
          unsupported_count: 0,
          misattributed_count: 0,
          quote_mismatch_count: 0,
          summary: 'Exact quote verified.',
        },
      },
    };
    let appendedBlockId = '';

    await page.route(/\/api\/editorial\/projects/, async (route) => {
      const url = route.request().url();
      const method = route.request().method();

      if (url.endsWith('/projects') && method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ projects: [project] }),
        });
        return;
      }

      if (url.endsWith(`/projects/${projectId}/script`) && method === 'POST') {
        const payload = route.request().postDataJSON();
        expect(payload.expected_script_id).toBe(initialScriptId);
        expect(payload.blocks).toHaveLength(2);
        expect(payload.blocks[0]).toEqual(project.script.blocks[0]);
        expect(payload.blocks[1]).toMatchObject({
          block_type: 'exact_quote', teacher_attributed: 'krishnaji', evidence_ids: ['ev-mc-2'],
        });
        appendedBlockId = payload.blocks[1].block_id;
        project = { ...project, status: 'review', script: { ...project.script, script_id: scriptId, blocks: payload.blocks } };
        await route.fulfill({ status: 200, json: project });
        return;
      }

      if (url.endsWith(`/projects/${projectId}/approve`) && method === 'POST') {
        expect(route.request().postDataJSON().script_id).toBe(scriptId);
        project = { ...project, status: 'approved' };
        await route.fulfill({ status: 200, json: project });
        return;
      }

      if (url.endsWith(`/projects/${projectId}/renders`) && method === 'POST') {
        const body = route.request().postDataJSON() as {
          script_id: string;
          segments?: Array<{ evidence_id: string; start_time_ms?: number; end_time_ms?: number }>;
        };
        recordedRenderPayloads.push(body);
        let offset = 0;
        const segs = (body.segments ?? []).map((s, idx) => {
          const start = s.start_time_ms ?? 250;
          const end = s.end_time_ms ?? 1250;
          const segment = {
            position: idx, evidence_id: s.evidence_id, start_time_ms: start, end_time_ms: end,
            output_start_ms: offset, output_end_ms: offset + end - start,
          };
          offset = segment.output_end_ms;
          return segment;
        });
        const job = {
          id: jobId,
          script_id: body.script_id,
          evidence_id: null,
          job_kind: 'sequence',
          segment_count: segs.length,
          segments: segs,
          state: 'completed',
          caption_status: 'partial',
          caption_cue_count: 1,
        };
        rendersList = [job];
        await route.fulfill({
          status: 202,
          contentType: 'application/json',
          body: JSON.stringify(job),
        });
        return;
      }

      if (url.endsWith(`/projects/${projectId}/renders`) && method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ renders: rendersList }),
        });
        return;
      }

      if (url.endsWith(`/renders/${jobId}/artifact`) && method === 'GET') {
        artifactDownloaded = true;
        await route.fulfill({
          status: 200,
          contentType: 'video/mp4',
          headers: { 'cache-control': 'private, no-store' },
          body: Buffer.from('\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom'),
        });
        return;
      }

      if (url.includes(`/renders/${jobId}/captions`) && method === 'GET') {
        if (url.includes('format=json')) {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            headers: { 'cache-control': 'private, no-store', 'x-caption-status': 'partial' },
            body: JSON.stringify({
              job_id: jobId,
              script_id: scriptId,
              job_kind: 'sequence',
              format: 'vtt',
              total_duration_ms: 2500,
              caption_status: 'partial',
              cue_count: 1,
              segments: [
                {
                  position: 0,
                  evidence_id: 'ev-mc-2',
                  source_id: 'src-2',
                  speaker: 'krishnaji',
                  language: 'en',
                  source_start_time_ms: 500,
                  source_end_time_ms: 2000,
                  requested_start_time_ms: 500,
                  requested_end_time_ms: 2000,
                  output_start_ms: 0,
                  output_end_ms: 1500,
                  is_clipped: false,
                  caption_coverage: 'passage',
                  missing_reason: null,
                  missing_ranges: [],
                  cue_count: 1,
                },
                {
                  position: 1,
                  evidence_id: 'ev-mc-1',
                  source_id: 'src-1',
                  speaker: 'preethaji',
                  language: 'en',
                  source_start_time_ms: 200,
                  source_end_time_ms: 2200,
                  requested_start_time_ms: 250,
                  requested_end_time_ms: 1250,
                  output_start_ms: 1500,
                  output_end_ms: 2500,
                  is_clipped: true,
                  caption_coverage: 'missing',
                  missing_reason: 'clipped_range_requires_cue_timestamps',
                  missing_ranges: [
                    { source_start_time_ms: 250, source_end_time_ms: 1250, output_start_ms: 1500, output_end_ms: 2500 },
                  ],
                  cue_count: 0,
                },
              ],
              cues: [
                {
                  cue_index: 0,
                  segment_position: 0,
                  evidence_id: 'ev-mc-2',
                  source_id: 'src-2',
                  speaker: 'krishnaji',
                  language: 'en',
                  source_start_time_ms: 500,
                  source_end_time_ms: 2000,
                  output_start_ms: 0,
                  output_end_ms: 1500,
                  text: 'Rest as the witness and stillness deepens.',
                  precision: 'passage',
                },
              ],
              missing_segments: [
                {
                  position: 1,
                  evidence_id: 'ev-mc-1',
                  caption_coverage: 'missing',
                  missing_reason: 'clipped_range_requires_cue_timestamps',
                  missing_ranges: [
                    { source_start_time_ms: 250, source_end_time_ms: 1250, output_start_ms: 1500, output_end_ms: 2500 },
                  ],
                },
              ],
            }),
          });
          return;
        }
        captionsDownloaded = true;
        await route.fulfill({
          status: 200,
          contentType: 'text/vtt; charset=utf-8',
          headers: { 'cache-control': 'private, no-store', 'x-caption-status': 'partial' },
          body: 'WEBVTT\n\n00:00:00.000 --> 00:00:01.500\n<v krishnaji>Rest as the witness and stillness deepens.</v>\n',
        });
        return;
      }

      await route.continue();
    });

    try {
      await signInAdmin(page, adminFixture.admin);
      await page.getByRole('tab', { name: /script & fact-check/i }).click();
      await page.getByRole('button', { name: /load projects/i }).click();

      const projectSelect = page.getByLabel('Choose an editorial project');
      await expect(projectSelect).toBeVisible({ timeout: 5_000 });
      await projectSelect.selectOption(projectId);

      await page.getByPlaceholder('Attributed teacher id (required for quotes)').fill('krishnaji');
      await page.getByPlaceholder('Evidence ID', { exact: true }).fill('ev-mc-2');
      await page.getByPlaceholder(/paste script segment/i).fill('Rest as the witness and stillness deepens.');
      await page.getByRole('button', { name: 'Append Block for Review' }).click();
      await page.getByRole('button', { name: 'Approve Attached Script' }).click();
      expect(appendedBlockId).toBeTruthy();

      await page.getByRole('button', { name: /\+ Sequence b1/i }).click();
      await page.getByRole('button', { name: `+ Sequence ${appendedBlockId}`, exact: true }).click();
      await expect(page.getByText('Ordered Multi-Clip Sequence (2 segments)')).toBeVisible();

      // Reorder b1 down so b2 is #1 and b1 is #2, then specify exact source ranges.
      await page.getByRole('button', { name: /^Down$/i }).first().click();
      await page.getByLabel('Segment 1 start ms').fill('500');
      await page.getByRole('button', { name: /Render Ordered Sequence \(2\)/i }).click();
      await expect(page.getByText('Enter a start and end time in milliseconds for clip 1.')).toBeVisible();
      expect(recordedRenderPayloads).toHaveLength(0);
      await page.getByLabel('Segment 1 end ms').fill('2000');
      await page.getByLabel('Segment 2 start ms').fill('250');
      await page.getByLabel('Segment 2 end ms').fill('1250');

      await page.getByRole('button', { name: /Render Ordered Sequence \(2\)/i }).click();

      await expect.poll(() => recordedRenderPayloads.length).toBe(1);
      expect(recordedRenderPayloads[0]).toEqual({
        script_id: scriptId,
        segments: [
          { evidence_id: 'ev-mc-2', start_time_ms: 500, end_time_ms: 2000 },
          { evidence_id: 'ev-mc-1', start_time_ms: 250, end_time_ms: 1250 },
        ],
      });

      await expect(page.getByText('sequence', { exact: true })).toBeVisible();
      await expect(page.getByText('completed', { exact: true })).toBeVisible();
      await expect(page.getByText(/#1 · ev-mc-2 \(500–2000ms → 0–1500ms\)/)).toBeVisible();
      await expect(page.getByText(/#2 · ev-mc-1 \(250–1250ms → 1500–2500ms\)/)).toBeVisible();

      await page.getByRole('button', { name: /download mp4/i }).click();
      await expect.poll(() => artifactDownloaded).toBe(true);

      await page.getByRole('button', { name: /download vtt/i }).first().click();
      await expect.poll(() => captionsDownloaded).toBe(true);

      const previewBtn = page.getByRole('button', { name: /preview & captions/i });
      await expect(previewBtn).toBeEnabled();
      await previewBtn.press('Enter');
      await expect(page.getByTestId('editorial-preview-video')).toBeVisible();
      await expect(page.getByTestId('caption-coverage-badge')).toHaveText('Captions: partial coverage');
      await expect(page.getByTestId('missing-caption-coverage')).toContainText('clipped_range_requires_cue_timestamps');
      await expect(page.getByTestId('active-caption-readout')).toContainText('Rest as the witness and stillness deepens.');

      const toggleCaptionsBtn = page.getByRole('button', { name: /toggle captions/i });
      await toggleCaptionsBtn.focus();
      await page.keyboard.press('Enter');
      await expect(toggleCaptionsBtn).toHaveAttribute('aria-pressed', 'false');
      await page.keyboard.press('Enter');
      await expect(toggleCaptionsBtn).toHaveAttribute('aria-pressed', 'true');

      const nextSegBtn = page.getByRole('button', { name: /next segment/i });
      await nextSegBtn.focus();
      await page.keyboard.press('Enter');
      await expect(page.getByTestId('segment-live-announcement')).toContainText('Jumped to segment 2 of 2: preethaji');
      await expect(page.getByTestId('active-caption-readout')).toContainText('No source-backed caption cue');
    } finally {
      await context.close();
    }
  });
  test('guards historical evidence and follows queued renders to completion', async ({ context, adminFixture }) => {
    test.setTimeout(90_000);
    await context.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    });
    const page = await context.newPage();
    const projectId = randomUUID();
    const jobId = randomUUID();
    let evidenceStatus: 'ineligible' | 'unavailable' | 'eligible' = 'ineligible';
    let failProjects = false;
    let renderReads = 0;
    let renderPosts = 0;
    const project = {
      project_id: projectId, title: 'Historical evidence', topic: 'Stillness', status: 'approved',
      approved_by: 'reviewer-1',
      script: {
        script_id: 'scr-status-1',
        blocks: [{ block_id: 'b1', block_type: 'exact_quote', text: 'A source excerpt.', teacher_attributed: 'preethaji', evidence_ids: ['ev-1'] }],
        verification: { passed: true, unsupported_count: 0, misattributed_count: 0, quote_mismatch_count: 0, summary: 'Previously verified.' },
      },
    };
    await page.route(/\/api\/editorial\/projects/, async (route) => {
      const url = route.request().url();
      if (url.endsWith('/projects') && route.request().method() === 'GET') {
        if (failProjects) return route.fulfill({ status: 503, json: { detail: 'Temporarily unavailable' } });
        return route.fulfill({ status: 200, json: { projects: [{ ...project, script_evidence_status: evidenceStatus }] } });
      }
      if (url.endsWith(`/projects/${projectId}/renders`)) {
        if (route.request().method() === 'POST') {
          renderPosts++;
          return route.fulfill({ status: 202, json: { id: jobId, script_id: 'scr-status-1', state: 'queued' } });
        }
        renderReads++;
        const state = renderReads === 1 ? 'queued' : renderReads === 2 ? 'rendering' : 'completed';
        return route.fulfill({ status: 200, json: { renders: [{ id: jobId, script_id: 'scr-status-1', job_kind: 'single', state }] } });
      }
      await route.continue();
    });
    try {
      await signInAdmin(page, adminFixture.admin);
      await page.getByRole('tab', { name: /script & fact-check/i }).click();
      const load = page.getByRole('button', { name: /load projects/i });
      await load.click();
      const select = page.getByLabel('Choose an editorial project');
      await select.selectOption(projectId);
      await expect(page.getByRole('status').filter({ hasText: /script evidence is ineligible/i })).toBeVisible();
      await expect(page.getByText('approved (historical)', { exact: true })).toBeVisible();
      await expect(page.getByRole('button', { name: /render clip|mark project published/i })).toHaveCount(0);

      evidenceStatus = 'unavailable';
      await load.click();
      await expect(page.getByRole('status').filter({ hasText: /eligibility could not be confirmed/i })).toBeVisible();
      await expect(page.getByRole('button', { name: /render clip|mark project published/i })).toHaveCount(0);

      evidenceStatus = 'eligible';
      await load.click();
      await expect(page.getByRole('status').filter({ hasText: /script evidence is currently eligible/i })).toBeVisible();
      await page.getByRole('button', { name: 'Render Clip b1' }).click();
      await expect(page.getByText('queued', { exact: true })).toBeVisible();
      await expect(page.getByText('rendering', { exact: true })).toBeVisible({ timeout: 5_000 });
      await expect(page.getByText('completed', { exact: true })).toBeVisible({ timeout: 5_000 });
      await expect(page.getByRole('button', { name: /download mp4/i })).toBeVisible();
      expect(renderPosts).toBe(1);
      expect(renderReads).toBeGreaterThanOrEqual(3);

      failProjects = true;
      await load.click();
      await expect(page.getByRole('status').filter({ hasText: /eligibility could not be confirmed/i })).toBeVisible();
      await expect(page.getByRole('button', { name: /render clip|download mp4|mark project published/i })).toHaveCount(0);
      expect(renderPosts).toBe(1);
    } finally {
      await context.close();
    }
  });

});
