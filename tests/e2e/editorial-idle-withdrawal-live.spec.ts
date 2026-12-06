/**
 * Real-browser idle-withdrawal proof for the three editorial evidence consumers (OPEN-ENG-20).
 *
 * M5 added idle withdrawal and bounded polling with Vitest fixtures only. This spec drives the
 * REAL stack of run_editorial_live_e2e.sh (local Supabase Auth + TOTP admin, real editorial
 * HTTP routes, disposable PostgREST/Postgres/Qdrant/Memgraph, no `page.route` mocks) and uses
 * Playwright's clock to let an admin sit idle past each panel's TTL:
 *   - research collection excerpts  (ResearchWorkspacePanel, 30 s)
 *   - Program Plan excerpts         (ProgramPlanPanel, 30 s)
 *   - Workbench evidence panel      (EditorialWorkbenchPage, 120 s)
 * After the idle jump the protected teaching text must be gone from the DOM, the expiry notice
 * must say it has to be reopened, and a deliberate reopen (a fresh server read) must bring it back.
 *
 * The fastForward jumps the page clock only; the server and Auth keep real time, so every reopen
 * is a genuine authorized request, not a replay of cached state.
 */
import { expect } from '@playwright/test';
import { dismissCookieBanner, dismissSafetyDisclaimer } from './support';
import { signInAdminWithTotp, test } from './editorial-live-fixtures';

// Just past each component's own TTL constant (30 s / 30 s / 120 s).
const PANEL_IDLE_MS = 30_500;
const WORKBENCH_IDLE_MS = 121_000;

test.describe('Live editorial idle withdrawal', () => {
  test.skip(!process.env.EDITORIAL_LIVE_SEED_JSON, 'Requires the disposable editorial live stack.');

  test('research excerpts, Program Plan and Workbench evidence are withdrawn after idle and need a reopen', async ({
    browser,
    liveFixtures,
  }) => {
    test.setTimeout(180_000);
    const { seed } = liveFixtures;
    const evidenceLine = (evidence: typeof seed.evidence_a) => `${evidence.title}: ${evidence.text}`;

    const ctx = await browser.newContext();
    // Installed before any navigation so every timer and Date.now() in the app is controllable.
    await ctx.clock.install();
    const page = await ctx.newPage();
    await signInAdminWithTotp(page, liveFixtures.author);
    await dismissSafetyDisclaimer(page);
    await dismissCookieBanner(page);
    await expect(page.getByRole('heading', { name: /editorial intelligence workbench/i })).toBeVisible();

    // Build a real dossier so the Workbench evidence panel has protected content to withdraw.
    await page.getByRole('tab', { name: /research dossier/i }).click();
    await page.getByPlaceholder('Editorial topic').fill(`Idle withdrawal topic ${Date.now()}`);
    await page.getByPlaceholder('Editorial objective').fill('Prove idle withdrawal in a real browser');
    await page.getByRole('button', { name: /build research dossier/i }).click();
    await expect(page.getByText(seed.evidence_a.title)).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText(seed.evidence_b.title)).toBeVisible({ timeout: 15_000 });

    // --- 1. Research collection excerpts ---------------------------------------------------
    const collection = `Idle Alpha ${Date.now()}`;
    await page.getByLabel('Collection name').fill(collection);
    await page.getByRole('button', { name: /^create collection$/i }).click();
    await page.getByRole('button', { name: collection }).click();
    await page.getByLabel('Evidence ID').fill(seed.evidence_a.evidence_id);
    await page.getByRole('button', { name: /^add evidence$/i }).click();
    await expect(page.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible({ timeout: 10_000 });

    await page.clock.fastForward(PANEL_IDLE_MS);
    await expect(page.getByText(evidenceLine(seed.evidence_a), { exact: true })).toHaveCount(0);
    await expect(page.getByText(/research view expired/i)).toBeVisible();
    // The shorter panel TTL must not take the (120 s) Workbench evidence panel with it.
    await expect(page.getByText(seed.evidence_a.title).first()).toBeVisible();

    // Reopen = a fresh authorized server read; the excerpt only comes back through it.
    await page.getByRole('button', { name: collection }).click();
    await expect(page.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible({ timeout: 10_000 });

    // --- 2. Program Plan excerpts ----------------------------------------------------------
    await page
      .locator('div.rounded-md.border.p-3', { hasText: seed.evidence_a.evidence_id })
      .getByRole('button', { name: /^use in script$/i })
      .click();
    await page.getByRole('button', { name: /create project, brief & outline/i }).click();
    const programCard = page.getByText('Program plan', { exact: true }).locator('../..');
    await programCard.getByRole('button', { name: /load program/i }).click();
    await programCard.getByRole('button', { name: /add session/i }).click();
    await programCard.getByLabel('Session title').fill('Idle withdrawal session');
    await programCard.getByLabel('Evidence IDs (comma separated)').fill(seed.evidence_a.evidence_id);
    const saved = page.waitForResponse((res) =>
      /\/api\/editorial\/projects\/[^/]+\/program$/.test(new URL(res.url()).pathname) &&
      res.request().method() === 'PUT',
    );
    await programCard.getByRole('button', { name: /save program/i }).click();
    expect((await saved).status()).toBe(200);
    await programCard.getByRole('button', { name: /load program/i }).click();
    await expect(programCard.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible({ timeout: 10_000 });

    await page.clock.fastForward(PANEL_IDLE_MS);
    await expect(programCard.getByText(evidenceLine(seed.evidence_a), { exact: true })).toHaveCount(0);
    await expect(programCard.getByText(/program plan view expired/i)).toBeVisible();

    await programCard.getByRole('button', { name: /load program/i }).click();
    await expect(programCard.getByText(evidenceLine(seed.evidence_a), { exact: true })).toBeVisible({ timeout: 10_000 });

    // --- 3. Workbench evidence panel -------------------------------------------------------
    await page.clock.fastForward(WORKBENCH_IDLE_MS);
    await expect(page.getByText(seed.evidence_a.title)).toHaveCount(0);
    await expect(page.getByText(seed.evidence_b.title)).toHaveCount(0);
    await expect(page.getByText(/cleared after inactivity/i)).toBeVisible();

    // Reopen by re-running research against the real server (the Script tab is active by now).
    await page.getByRole('tab', { name: /research dossier/i }).click();
    await page.getByPlaceholder('Editorial topic').fill(`Idle withdrawal reopen ${Date.now()}`);
    await page.getByPlaceholder('Editorial objective').fill('Reopen after idle withdrawal');
    await page.getByRole('button', { name: /build research dossier/i }).click();
    await expect(page.getByText(seed.evidence_a.title)).toBeVisible({ timeout: 15_000 });

    await ctx.close();
  });
});
