/**
 * Live Editorial Workbench-to-Worker E2E journey.
 *
 * Uses NO Playwright network mocks (`page.route`) for `/api/editorial/*`:
 * - Local Supabase Auth + Postgres (`user_roles` + real TOTP MFA AAL2 step-up)
 * - Real FastAPI editorial HTTP routes (`editorial_live_app.py`)
 * - Disposable PostgreSQL/PostgREST, Qdrant, Memgraph, Redis, Celery editorial worker, and FFmpeg
 *
 * Substitutes disclosed in environment:
 * - Deterministic 3-d embedding vector replacing live embedding inference
 * - Authorized synthetic FFmpeg lavfi MP4 clips and synthetic test identities
 */
import { test as base, expect, type Page } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { createHmac } from 'node:crypto';
import { readFileSync } from 'node:fs';
import {
  discoverLocalSupabaseConfig,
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

function withdrawSeededRelease(releaseId: string, reason: string): void {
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

const test = base.extend<{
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

test.describe('Live Editorial Workbench to Worker E2E', () => {
  test.skip(!process.env.EDITORIAL_LIVE_SEED_JSON, 'Requires the disposable editorial live stack.');
  test('real Auth + editorial HTTP + Celery/FFmpeg single and ordered renders + stale revision and withdrawal denial', async ({
    browser,
    liveFixtures,
  }) => {
    test.setTimeout(150_000);
    const { seed } = liveFixtures;
    const projectTopic = `Live Worker Topic ${Date.now()}`;

    // 1. Non-admin seeker must be denied access to /admin/editorial.
    const nonAdminCtx = await browser.newContext();
    const nonAdminPage = await nonAdminCtx.newPage();
    await nonAdminPage.goto('/admin/login?redirect=%2Fadmin%2Feditorial');
    await dismissSafetyDisclaimer(nonAdminPage);
    await dismissCookieBanner(nonAdminPage);
    await nonAdminPage.locator('#admin-email').fill(liveFixtures.seeker.email);
    await nonAdminPage.locator('#admin-password').fill(liveFixtures.seeker.password);
    await nonAdminPage.getByRole('button', { name: /^sign in$/i }).click();
    await expect(nonAdminPage.getByText(/not an admin/i)).toBeVisible({ timeout: 10_000 });
    await nonAdminPage.goto('/admin/editorial');
    await expect(nonAdminPage).toHaveURL(/\/admin\/login|\/auth/, { timeout: 10_000 });
    await nonAdminCtx.close();

    // 2. Author AAL2 sign-in -> real research dossier -> project -> claim-mapped 2-block script -> self-approve denied.
    const authorCtx = await browser.newContext();
    const authorPage = await authorCtx.newPage();
    await signInAdminWithTotp(authorPage, liveFixtures.author);
    await expect(authorPage.getByRole('heading', { name: /editorial intelligence workbench/i })).toBeVisible();

    // Session preparation uses the real authorized project/dossier/brief/outline endpoints.
    await authorPage.getByLabel('Session theme').fill('Fixture retreat session');
    await authorPage.getByLabel('Audience').fill('Fixture participants');
    await authorPage.getByLabel('Session goal').fill('Explore quiet attention');
    await authorPage.getByLabel('Duration in minutes').fill('45');
    await authorPage.getByRole('button', { name: /prepare draft session/i }).click();
    await expect(authorPage.getByText(/opening framing \(editorial narration\)/i)).toBeVisible({ timeout: 20_000 });
    await authorPage.getByRole('tab', { name: /research dossier/i }).click();

    await authorPage.getByPlaceholder('Editorial topic').fill(projectTopic);
    await authorPage.getByPlaceholder('Editorial objective').fill('Verify claim-grounded render and captions');
    await authorPage.getByRole('button', { name: /build research dossier/i }).click();

    await expect(authorPage.getByText(seed.evidence_a.title)).toBeVisible({ timeout: 15_000 });
    await expect(authorPage.getByText(seed.evidence_b.title)).toBeVisible({ timeout: 15_000 });

    // Exercise the collection panel through the real authenticated API and disposable
    // PostgREST/PostgreSQL. This catches missing fixture migrations and UI/API contract drift.
    const collectionAlpha = `Live Alpha ${Date.now()}`;
    const collectionBeta = `Live Beta ${Date.now()}`;
    const evidenceLine = (evidence: typeof seed.evidence_a) => `${evidence.title}: ${evidence.text}`;
    await authorPage.getByLabel('Collection name').fill(collectionAlpha);
    await authorPage.getByRole('button', { name: /^create collection$/i }).click();
    await expect(authorPage.getByRole('button', { name: collectionAlpha })).toBeVisible({ timeout: 10_000 });
    await authorPage.getByRole('button', { name: collectionAlpha }).click();
    await authorPage.getByLabel('Evidence ID').fill(seed.evidence_a.evidence_id);
    await authorPage.getByRole('button', { name: /^add evidence$/i }).click();
    await expect(authorPage.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible({ timeout: 10_000 });
    await authorPage.getByLabel('Evidence ID').fill(seed.evidence_b.evidence_id);
    await authorPage.getByRole('button', { name: /^add evidence$/i }).click();
    await expect(authorPage.getByText(evidenceLine(seed.evidence_b), { exact: true })).toBeVisible({ timeout: 10_000 });

    await authorPage.getByLabel('Collection name').fill(collectionBeta);
    await authorPage.getByRole('button', { name: /^create collection$/i }).click();
    await expect(authorPage.getByRole('button', { name: collectionBeta })).toBeVisible({ timeout: 10_000 });
    await authorPage.getByRole('button', { name: collectionBeta }).click();
    await authorPage.getByLabel('Evidence ID').fill(seed.evidence_a.evidence_id);
    await authorPage.getByRole('button', { name: /^add evidence$/i }).click();
    await expect(authorPage.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible({ timeout: 10_000 });

    // Reload from the store, select both saved collections, then compare current governed evidence.
    await authorPage.getByRole('button', { name: /^load collections$/i }).click();
    await expect(authorPage.getByLabel(collectionAlpha)).toBeVisible({ timeout: 10_000 });
    await expect(authorPage.getByLabel(collectionBeta)).toBeVisible({ timeout: 10_000 });
    await authorPage.getByLabel(collectionAlpha).check();
    await authorPage.getByLabel(collectionBeta).check();
    const comparisonResponse = () => authorPage.waitForResponse((response) =>
      new URL(response.url()).pathname === '/api/editorial/comparisons' && response.request().method() === 'POST',
    );
    const initialComparison = comparisonResponse();
    await authorPage.getByRole('button', { name: /^compare selected$/i }).click();
    const initialComparisonResponse = await initialComparison;
    expect(initialComparisonResponse.ok()).toBe(true);
    const initialComparisonData = await initialComparisonResponse.json();
    expect(initialComparisonData.agreement).toEqual([seed.evidence_a.evidence_id]);
    expect(initialComparisonData.sets).toEqual(expect.arrayContaining([
      expect.objectContaining({ label: collectionAlpha, only_here: [seed.evidence_b.evidence_id] }),
      expect.objectContaining({ label: collectionBeta, only_here: [] }),
    ]));
    const comparison = authorPage.getByText('Shared evidence', { exact: true }).locator('..');
    await expect(comparison.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible({ timeout: 10_000 });
    await expect(authorPage.getByText(evidenceLine(seed.evidence_a), { exact: true })).toHaveCount(1);
    const alphaOnly = comparison.getByText(`Only in ${collectionAlpha}`, { exact: true }).locator('..');
    await expect(alphaOnly.getByText(evidenceLine(seed.evidence_b), { exact: true })).toBeVisible();

    // Select evidence_a via "Use in Script" -> switches cleanly to Script & Fact-Check tab
    const useButtons = authorPage.getByRole('button', { name: /^use in script$/i });
    await expect(useButtons).toHaveCount(2);
    await authorPage
      .locator('div.rounded-md.border.p-3', { hasText: seed.evidence_a.evidence_id })
      .getByRole('button', { name: /^use in script$/i })
      .click();

    const scriptEvidence = authorPage.getByRole('tabpanel', { name: /script & fact-check/i }).getByPlaceholder('Evidence ID');
    await expect(scriptEvidence).toHaveValue(seed.evidence_a.evidence_id);
    await expect(authorPage.getByPlaceholder('Attributed teacher id (required for quotes)')).toHaveValue('preethaji');
    await expect(authorPage.getByPlaceholder('Paste script segment or quotation to verify against the dossier...')).toHaveValue(seed.evidence_a.text);
    await authorPage.getByRole('button', { name: /create project, brief & outline/i }).click();
    await expect(authorPage.getByRole('button', { name: /attach script for review/i })).toBeEnabled({ timeout: 10_000 });

    const programCard = authorPage.getByText('Program plan', { exact: true }).locator('../..');
    const saveProgram = async () => {
      const response = authorPage.waitForResponse((res) =>
        /\/api\/editorial\/projects\/[^/]+\/program$/.test(new URL(res.url()).pathname) &&
        res.request().method() === 'PUT',
      );
      await programCard.getByRole('button', { name: /save program/i }).click();
      const saved = await response;
      expect(saved.status()).toBe(200);
      return saved;
    };
    const addSession = programCard.getByRole('button', { name: /add session/i });
    await expect(addSession).toBeDisabled();
    await programCard.getByRole('button', { name: /load program/i }).click();
    await addSession.click();
    await programCard.getByLabel('Session title').fill('Synthetic opening session');
    await programCard.getByLabel('Evidence IDs (comma separated)').fill(seed.evidence_a.evidence_id);
    const firstProgram = await saveProgram();
    const storedSession = (await firstProgram.json()).program.sessions[0];
    const seededNotes = 'Synthetic facilitator instructions.';
    const notesSeed = await authorPage.request.put(firstProgram.url(), {
      headers: { Authorization: (await firstProgram.request().allHeaders()).authorization! },
      data: { sessions: [{
        session_id: storedSession.session_id,
        title: storedSession.title,
        evidence_ids: [seed.evidence_a.evidence_id],
        notes: seededNotes,
      }] },
    });
    expect(notesSeed.ok()).toBe(true);
    await programCard.getByRole('button', { name: /load program/i }).click();
    await expect(programCard.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible();
    const titleInput = programCard.getByLabel('Session title');
    await expect(titleInput).toHaveValue('Synthetic opening session');
    await titleInput.fill('Synthetic revised session');
    const editedProgram = await saveProgram();
    expect((await editedProgram.json()).program.sessions[0]).toMatchObject({
      title: 'Synthetic revised session',
      notes: seededNotes,
    });

    await authorPage.getByRole('button', { name: /attach script for review/i }).click();
    await expect(authorPage.getByTestId('active-script-revision')).toBeVisible({ timeout: 10_000 });
    const firstRev = (await authorPage.getByTestId('active-script-revision').innerText()).match(
      /Script Revision:\s*([^\s]+)/i,
    )![1];

    // Pick evidence_b from Research Dossier -> append block b2
    await authorPage.getByRole('tab', { name: /research dossier/i }).click();
    await authorPage
      .locator('div.rounded-md.border.p-3', { hasText: seed.evidence_b.evidence_id })
      .getByRole('button', { name: /^use in script$/i })
      .click();
    await expect(scriptEvidence).toHaveValue(seed.evidence_b.evidence_id);
    await expect(authorPage.getByPlaceholder('Paste script segment or quotation to verify against the dossier...')).toHaveValue(seed.evidence_b.text);
    await expect(authorPage.getByPlaceholder('Attributed teacher id (required for quotes)')).toHaveValue('krishnaji');
    await authorPage.getByRole('button', { name: /append block for review/i }).click();
    await expect(authorPage.getByTestId('active-script-revision')).not.toContainText(firstRev, { timeout: 10_000 });

    const activeRevText = await authorPage.getByTestId('active-script-revision').innerText();
    const revMatch = activeRevText.match(/Script Revision:\s*([^\s]+)/i);
    expect(revMatch).not.toBeNull();
    const initialRev = revMatch![1];

    // Author self-approval must be rejected cleanly with surfaced API detail.
    await authorPage.getByRole('button', { name: /approve attached script/i }).click();
    await expect(authorPage.getByRole('alert')).toContainText(/422|403|409|reviewer|author|different/i, { timeout: 10_000 });

    // 3. Reviewer AAL2 sign-in -> approve -> single-clip preservation -> ordered multi-clip render -> preview & exports.
    const reviewerCtx = await browser.newContext({ acceptDownloads: true });
    const reviewerPage = await reviewerCtx.newPage();
    await signInAdminWithTotp(reviewerPage, liveFixtures.reviewer);
    await reviewerPage.getByRole('tab', { name: /script & fact-check/i }).click();

    await reviewerPage.getByRole('button', { name: /load projects/i }).click();
    const projectSelect = reviewerPage.getByLabel('Choose an editorial project');
    const matchingOption = projectSelect.locator('option', { hasText: projectTopic });
    await expect(matchingOption).toHaveCount(1, { timeout: 10_000 });
    const projectId = await matchingOption.getAttribute('value');
    expect(projectId).toBeTruthy();
    await projectSelect.selectOption(projectId!);

    await reviewerPage.getByRole('tab', { name: /research dossier/i }).click();
    const [dossierDownload] = await Promise.all([
      reviewerPage.waitForEvent('download'),
      reviewerPage.getByRole('button', { name: /download checked dossier/i }).click(),
    ]);
    const dossierReport = JSON.parse(readFileSync((await dossierDownload.path())!, 'utf8'));
    expect(dossierReport.evidence.map((item: { evidence_id: string }) => item.evidence_id)).toContain(seed.evidence_a.evidence_id);
    expect(dossierReport.evidence[0]).not.toHaveProperty('text');
    expect(dossierReport.evidence[0]).not.toHaveProperty('provenance');
    await reviewerPage.getByRole('tab', { name: /script & fact-check/i }).click();

    await expect(reviewerPage.getByTestId('active-script-revision')).toContainText(initialRev, { timeout: 10_000 });
    await reviewerPage.getByPlaceholder('Reviewer notes').fill('Live worker verification approved');
    await reviewerPage.getByRole('button', { name: /approve attached script/i }).click();
    await expect(reviewerPage.getByTestId('approved-script-revision')).toContainText(initialRev, { timeout: 10_000 });

    // 3a. Preserve single-clip behavior: render Clip b1 -> real FFmpeg output + Download MP4 & VTT
    await reviewerPage.getByRole('button', { name: /^render clip b1$/i }).click();
    const singleRenderCard = reviewerPage.locator('div.rounded-md.border.p-2', { hasText: 'single' }).first();
    await expect(singleRenderCard).toContainText('completed', { timeout: 40_000 });
    await expect(singleRenderCard).toContainText(`rev ${initialRev}`);

    const [singleMp4Download] = await Promise.all([
      reviewerPage.waitForEvent('download'),
      singleRenderCard.getByRole('button', { name: /^download mp4$/i }).click(),
    ]);
    const singleMp4Bytes = readFileSync((await singleMp4Download.path())!);
    expect(singleMp4Bytes.byteLength).toBeGreaterThan(1000);

    const [singleVttDownload] = await Promise.all([
      reviewerPage.waitForEvent('download'),
      singleRenderCard.getByRole('button', { name: /^download vtt$/i }).click(),
    ]);
    const singleVttText = readFileSync((await singleVttDownload.path())!, 'utf8');
    expect(singleVttText).toContain('WEBVTT');
    expect(singleVttText).toContain('Quiet awareness');

    // 3b. Ordered multi-clip render: add second block (b2/UUID) then b1, move b1 Up -> [b1(ev_a 250..1250), b2(ev_b 500..2000)]
    await reviewerPage.getByRole('button', { name: /^\+ sequence /i }).nth(1).click();
    await reviewerPage.getByRole('button', { name: /^\+ sequence b1$/i }).click();
    await reviewerPage.getByRole('button', { name: /^up$/i }).nth(1).click();

    await reviewerPage.getByLabel('Segment 1 start ms').fill('250');
    await reviewerPage.getByLabel('Segment 1 end ms').fill('1250');
    await reviewerPage.getByLabel('Segment 2 start ms').fill('500');
    await reviewerPage.getByLabel('Segment 2 end ms').fill('2000');

    await reviewerPage.getByRole('button', { name: /render ordered sequence \(2\)/i }).click();
    const sequenceRenderCard = reviewerPage.locator('div.rounded-md.border.p-2', { hasText: 'sequence' }).first();
    await expect(sequenceRenderCard).toContainText('completed', { timeout: 45_000 });
    await expect(sequenceRenderCard).toContainText('captions: partial');
    await expect(sequenceRenderCard).toContainText(`rev ${initialRev}`);
    await expect(sequenceRenderCard).toContainText('0–1000ms');
    await expect(sequenceRenderCard).toContainText('1000–2500ms');

    // Accessible playback, caption toggle button & 'c' shortcut, Next Segment + live announcement
    await sequenceRenderCard.getByRole('button', { name: /preview & captions/i }).click();
    const previewRegion = reviewerPage.getByRole('region', { name: /editorial render preview player/i });
    await expect(previewRegion).toBeVisible();
    await expect(previewRegion.getByTestId('caption-coverage-badge')).toContainText(/captions:\s*partial coverage/i);
    const videoEl = previewRegion.getByTestId('editorial-preview-video');
    await expect
      .poll(async () => videoEl.evaluate((v: HTMLVideoElement) => ({ readyState: v.readyState, duration: v.duration })), {
        timeout: 15_000,
      })
      .toMatchObject({ readyState: expect.any(Number) });
    const mediaMeta = await videoEl.evaluate((v: HTMLVideoElement) => ({
      readyState: v.readyState,
      duration: v.duration,
      src: v.src,
    }));
    expect(mediaMeta.readyState).toBeGreaterThanOrEqual(1);
    expect(mediaMeta.duration).toBeGreaterThan(2.0);
    expect(mediaMeta.src).toContain('blob:');

    // Active caption toggles via button & 'c' keyboard shortcut
    await expect(previewRegion.getByTestId('active-caption-readout')).toContainText('Quiet awareness');
    await previewRegion.getByRole('button', { name: /toggle captions/i }).click();
    await expect(previewRegion.getByRole('button', { name: /toggle captions/i })).toHaveAttribute('aria-pressed', 'false');
    await previewRegion.focus();
    await previewRegion.press('c');
    await expect(previewRegion.getByRole('button', { name: /toggle captions/i })).toHaveAttribute('aria-pressed', 'true');

    // Segment navigation + missing-timing coverage disclosure
    await previewRegion.getByRole('button', { name: /next segment/i }).click();
    await expect(previewRegion.getByTestId('segment-live-announcement')).toContainText(/segment 2/i);
    await expect(previewRegion.getByTestId('missing-caption-coverage')).toContainText(/clipped_range_requires_cue_timestamps/i);

    // Real authorized exports: MP4, VTT, SRT, JSON
    const [seqMp4Download] = await Promise.all([
      reviewerPage.waitForEvent('download'),
      sequenceRenderCard.getByRole('button', { name: /^download mp4$/i }).click(),
    ]);
    const seqMp4Bytes = readFileSync((await seqMp4Download.path())!);
    expect(seqMp4Bytes.byteLength).toBeGreaterThan(1500);
    expect(seqMp4Bytes.includes(Buffer.from('ftyp'))).toBe(true);

    const [seqVttDownload] = await Promise.all([
      reviewerPage.waitForEvent('download'),
      sequenceRenderCard.getByRole('button', { name: /^download vtt$/i }).click(),
    ]);
    const seqVttText = readFileSync((await seqVttDownload.path())!, 'utf8');
    expect(seqVttText).toContain('00:00:00.000 --> 00:00:00.500');
    expect(seqVttText).toContain('Quiet awareness');
    expect(seqVttText).toContain('00:00:00.500 --> 00:00:01.000');
    expect(seqVttText).toContain('listens');
    expect(seqVttText).not.toContain('without judgment.');

    const [seqSrtDownload] = await Promise.all([
      reviewerPage.waitForEvent('download'),
      sequenceRenderCard.getByRole('button', { name: /^download srt$/i }).click(),
    ]);
    const seqSrtText = readFileSync((await seqSrtDownload.path())!, 'utf8');
    expect(seqSrtText).toContain('00:00:00,000 --> 00:00:00,500');
    expect(seqSrtText).toContain('00:00:00,500 --> 00:00:01,000');

    const [seqJsonDownload] = await Promise.all([
      reviewerPage.waitForEvent('download'),
      sequenceRenderCard.getByRole('button', { name: /^download json$/i }).click(),
    ]);
    const seqJson = JSON.parse(readFileSync((await seqJsonDownload.path())!, 'utf8'));
    expect(seqJson.caption_status).toBe('partial');
    expect(seqJson.cues).toHaveLength(2);
    expect(seqJson.missing_segments).toEqual([
      expect.objectContaining({
        missing_reason: 'clipped_range_requires_cue_timestamps',
        missing_ranges: [
          expect.objectContaining({
            output_start_ms: 1000,
            output_end_ms: 2500,
          }),
        ],
      }),
    ]);

    // Close preview so we test reopening/denial cleanly after revision change
    await sequenceRenderCard.getByRole('button', { name: /hide preview/i }).click();

    // 4. Stale revision denial: Author attaches new revision; Reviewer attempts stale exports -> 422 surfaced!
    await scriptEvidence.fill(seed.evidence_a.evidence_id);
    await authorPage.getByPlaceholder('Attributed teacher id (required for quotes)').fill('preethaji');
    await authorPage.locator('textarea').fill('Quiet awareness listens without judgment.');
    await authorPage.getByRole('button', { name: /attach script for review/i }).click();
    await expect(authorPage.getByTestId('active-script-revision')).not.toContainText(initialRev, { timeout: 10_000 });
    const bumpedRevText = await authorPage.getByTestId('active-script-revision').innerText();
    expect(bumpedRevText).not.toContain(initialRev);
    const bumpedRev = bumpedRevText.match(/Script Revision:\s*([^\s]+)/i)![1];

    // Before Reviewer reloads, existing sequence render buttons hit real API and must be denied with 422!
    await sequenceRenderCard.getByRole('button', { name: /^download mp4$/i }).click();
    await expect(reviewerPage.getByRole('alert')).toContainText(/422|revision|stale|approved/i, { timeout: 10_000 });
    await sequenceRenderCard.getByRole('button', { name: /^download vtt$/i }).click();
    await expect(reviewerPage.getByRole('alert')).toContainText(/422|revision|stale|approved/i, { timeout: 10_000 });
    await sequenceRenderCard.getByRole('button', { name: /preview & captions/i }).click();
    await expect(reviewerPage.getByRole('region', { name: /editorial render preview player/i }).getByRole('alert')).toContainText(
      /422|revision|stale|approved/i,
      { timeout: 10_000 },
    );

    // Reviewer reloads projects -> stale v1 renders are filtered out; Reviewer approves bumpedRev and renders fresh clip.
    await reviewerPage.getByRole('button', { name: /load projects/i }).click();
    await projectSelect.selectOption(projectId!);
    await expect(reviewerPage.getByTestId('active-script-revision')).toContainText(bumpedRev, { timeout: 10_000 });
    await reviewerPage.getByRole('button', { name: /approve attached script/i }).click();
    await expect(reviewerPage.getByTestId('approved-script-revision')).toContainText(bumpedRev, { timeout: 10_000 });

    await reviewerPage.getByRole('button', { name: /^render clip b1$/i }).click();
    const freshRenderCard = reviewerPage.locator('div.rounded-md.border.p-2', { hasText: `rev ${bumpedRev}` }).first();
    await expect(freshRenderCard).toContainText('completed', { timeout: 40_000 });

    await freshRenderCard.getByRole('button', { name: /preview & captions/i }).click();
    const openPreview = reviewerPage.getByRole('region', { name: /editorial render preview player/i });
    const previewDownload = openPreview.getByRole('button', { name: /download captions webvtt/i });
    await expect(previewDownload).toBeVisible({ timeout: 10_000 });

    // The reviewer leaves the preview idle while the source is withdrawn.
    await reviewerPage.bringToFront();
    await expect(openPreview.getByTestId('editorial-preview-video')).toBeVisible();
    await expect(openPreview.getByTestId('active-caption-readout')).toBeVisible();
    withdrawSeededRelease(seed.evidence_a.release_id, 'Live E2E withdrawal verification');
    const authorizationResponse = await reviewerPage.waitForResponse((response) =>
      response.request().method() === 'GET' && new URL(response.url()).pathname.endsWith('/authorization'),
      { timeout: 45_000 },
    );
    expect(authorizationResponse.status()).toBe(422);
    await expect(openPreview.getByRole('alert')).toContainText(/authorization is unavailable/i);
    await expect(openPreview.locator('video')).toHaveCount(0);
    await expect(openPreview.getByTestId('active-caption-readout')).toHaveCount(0);
    await expect(previewDownload).toHaveCount(0);

    await programCard.getByRole('button', { name: /load program/i }).click();
    await expect(programCard.getByText(/unavailable: withdrawn or no longer eligible/i)).toBeVisible();
    await expect(programCard.getByText(evidenceLine(seed.evidence_a), { exact: true })).toHaveCount(0);
    await authorPage.getByRole('button', { name: collectionBeta }).click();
    await expect(authorPage.getByText('Unavailable: withdrawn or no longer eligible', { exact: true })).toBeVisible();
    await expect(authorPage.getByText(evidenceLine(seed.evidence_a), { exact: true })).toHaveCount(0);
    await expect(comparison).toHaveCount(0);
    const refreshedComparison = comparisonResponse();
    await authorPage.getByRole('button', { name: /^compare selected$/i }).click();
    const refreshedComparisonResponse = await refreshedComparison;
    expect(refreshedComparisonResponse.ok()).toBe(true);
    const refreshedComparisonData = await refreshedComparisonResponse.json();
    expect(refreshedComparisonData.agreement).toEqual([]);
    expect(Object.keys(refreshedComparisonData.evidence)).toEqual([seed.evidence_b.evidence_id]);
    await expect(comparison.getByText('No shared evidence.', { exact: true })).toBeVisible();
    await expect(comparison.getByText(evidenceLine(seed.evidence_a), { exact: true })).toHaveCount(0);
    await expect(alphaOnly.getByText(evidenceLine(seed.evidence_b), { exact: true })).toBeVisible();
    await freshRenderCard.getByRole('button', { name: /hide preview/i }).click();

    const artifactResponse = reviewerPage.waitForResponse((response) =>
      response.request().method() === 'GET' && new URL(response.url()).pathname.endsWith('/artifact'),
    );
    await freshRenderCard.getByRole('button', { name: /^download mp4$/i }).click();
    expect((await artifactResponse).status()).toBe(422);
    await expect(reviewerPage.getByRole('alert')).toContainText(/422|withdrawn|authorized|grant/i, { timeout: 10_000 });

    const captionResponse = reviewerPage.waitForResponse((response) =>
      response.request().method() === 'GET' && new URL(response.url()).pathname.endsWith('/captions'),
    );
    await freshRenderCard.getByRole('button', { name: /^download vtt$/i }).click();
    expect((await captionResponse).status()).toBe(422);
    await expect(reviewerPage.getByRole('alert')).toContainText(/422|withdrawn|authorized|grant/i, { timeout: 10_000 });

    await freshRenderCard.getByRole('button', { name: /preview & captions/i }).click();
    await expect(reviewerPage.getByRole('region', { name: /editorial render preview player/i }).getByRole('alert')).toContainText(
      /422|withdrawn|authorized|grant/i,
      { timeout: 10_000 },
    );

    await reviewerPage.getByRole('tab', { name: /research dossier/i }).click();
    const dossierDenied = reviewerPage.waitForResponse((response) =>
      response.request().method() === 'GET' && new URL(response.url()).pathname.endsWith('/dossier/export'),
    );
    await reviewerPage.getByRole('button', { name: /download checked dossier/i }).click();
    expect((await dossierDenied).status()).toBe(409);

    await authorCtx.close();
    await reviewerCtx.close();
  });
});
