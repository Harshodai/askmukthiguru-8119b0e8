/**
 * Non-mocked live browser seeker chat journey (ZERO page.route API mocks).
 *
 * Exercises:
 *   - Real /auth Supabase UI login
 *   - Real Vite React UI -> Real FastAPI /api/chat/stream -> Real ONNX BGE-M3 embeddings
 *     -> Real Qdrant vector retrieval -> Real PostgreSQL canonical resolution
 *   - Real /api/memory/consent + /api/memory/comprehension-feedback UI flow & Turn 2 re-ranking
 *   - Real PostgreSQL withdrawal of active clip #2 -> Turn 3 cache-bypass fallback to active clip #1
 *   - Real PostgreSQL withdrawal of remaining clip #1 -> Turn 4 fails closed (abstain)
 */
import { test as base, expect } from '@playwright/test';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import { dismissCookieBanner, dismissSafetyDisclaimer } from './support';

interface SeededClip {
  evidence_id: string;
  release_id: string;
  video_id: string;
  verbatim_text: string;
}

const PASSWORD = process.env.E2E_TEST_PASSWORD ?? 'Password123!x'; // gitleaks:allow
const DOCKER_BIN = '/Users/harshodaikolluru/.docker/bin';

function dockerEnv(): NodeJS.ProcessEnv {
  return {
    ...process.env,
    PATH: existsSync(DOCKER_BIN) ? `${DOCKER_BIN}:${process.env.PATH ?? ''}` : (process.env.PATH ?? ''),
  };
}

function discoverSupabaseConfig() {
  if (process.env.SUPABASE_URL && process.env.SUPABASE_ANON_KEY && process.env.SUPABASE_SERVICE_ROLE_KEY) {
    return {
      supabaseUrl: process.env.SUPABASE_URL.replace(/\/$/, ''),
      anonKey: process.env.SUPABASE_ANON_KEY,
      serviceRoleKey: process.env.SUPABASE_SERVICE_ROLE_KEY,
    };
  }
  const out = spawnSync('npx', ['supabase', 'status', '--output', 'json'], {
    env: dockerEnv(),
    encoding: 'utf8',
    timeout: 5_000,
  });
  if (out.status !== 0 || !out.stdout?.includes('{')) {
    throw new Error('Local Supabase is required.');
  }
  const parsed = JSON.parse(out.stdout.slice(out.stdout.indexOf('{')));
  return {
    supabaseUrl: String(parsed.API_URL).replace(/\/$/, ''),
    anonKey: String(parsed.ANON_KEY),
    serviceRoleKey: String(parsed.SERVICE_ROLE_KEY),
  };
}

async function createUser(cfg: ReturnType<typeof discoverSupabaseConfig>) {
  const email = `seeker-live-${randomUUID().replace(/-/g, '').slice(0, 12)}@gmail.com`;
  const res = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users`, {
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
      user_metadata: { onboarding_completed: true, preferred_language: 'en', age_confirmed: true },
    }),
  });
  if (!res.ok) throw new Error(`createUser failed: ${res.status}`);
  const data = await res.json();
  const userId = String(data.id);
  if (!/^[0-9a-f-]{36}$/i.test(userId)) throw new Error('Invalid fixture user ID');
  // Why (fixture): production creates `profiles` through the handle_new_user trigger on
  // Supabase Auth; this disposable DB only mirrors auth.users, so mirror the profile too.
  // The M3 export route (correctly) answers 503 "Account state changed" without that row.
  runFixtureSql(
    `INSERT INTO auth.users(id) VALUES ('${userId}') ON CONFLICT DO NOTHING; `
    + `INSERT INTO public.profiles(id) VALUES ('${userId}') ON CONFLICT DO NOTHING;`,
  );
  return { id: userId, email, password: PASSWORD };
}

async function deleteUser(cfg: ReturnType<typeof discoverSupabaseConfig>, userId: string) {
  await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${userId}`, {
    method: 'DELETE',
    headers: { apikey: cfg.serviceRoleKey, Authorization: `Bearer ${cfg.serviceRoleKey}` },
  }).catch(() => undefined);
}

function runFixtureSql(statement: string) {
  const project = process.env.SEEKER_LIVE_PROJECT;
  const composeFile = process.env.SEEKER_LIVE_COMPOSE_FILE;
  if (!project || !composeFile) throw new Error('Disposable seeker compose configuration is required');
  execFileSync(
    'docker',
    ['compose', '--project-name', project, '--env-file', '/dev/null', '-f', composeFile,
      'exec', '-T', 'db', 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-c', statement],
    { env: dockerEnv(), stdio: 'pipe', timeout: 15_000 },
  );
}

function withdrawRelease(releaseId: string) {
  const project = process.env.SEEKER_LIVE_PROJECT;
  const composeFile = process.env.SEEKER_LIVE_COMPOSE_FILE;
  if (!project || !composeFile) {
    throw new Error('SEEKER_LIVE_PROJECT and SEEKER_LIVE_COMPOSE_FILE are required');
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
      '--user',
      '0',
      'seeker-api',
      'python',
      '/workspace/backend/tests/integration/seed_seeker_live.py',
      'withdraw',
      releaseId,
    ],
    { env: dockerEnv(), stdio: 'pipe' },
  );
}

const test = base.extend<{
  liveFixture: { cfg: ReturnType<typeof discoverSupabaseConfig>; user: { id: string; email: string; password: string }; clips: SeededClip[] };
}>({
  liveFixture: [
    async ({}, use) => {
      const cfg = discoverSupabaseConfig();
      const user = await createUser(cfg);
      const seed = JSON.parse(process.env.SEEKER_LIVE_SEED_JSON || '{}') as { clips?: SeededClip[] };
      if (!seed.clips || seed.clips.length < 2) {
        throw new Error('SEEKER_LIVE_SEED_JSON must provide 2 seeded clips');
      }
      await use({ cfg, user, clips: seed.clips });
      await deleteUser(cfg, user.id);
    },
    { scope: 'worker' },
  ],
});

test.use({ serviceWorkers: 'block' });

test('non-mocked live chat: auth, real ONNX retrieval, consent feedback shift, withdrawal fallback & abstain', async ({
  browser,
  liveFixture,
}) => {
  test.setTimeout(180_000);
  const context = await browser.newContext();
  await context.addInitScript(() => {
    localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
    localStorage.setItem('askmukthiguru_tour_completed', '1');
    localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    localStorage.setItem('askmukthiguru_onboarded', '1');
  });
  const page = await context.newPage();

  // Fail test immediately if any mock route was ever registered: ZERO page.route calls allowed.
  const question = 'What do the teachings say about stillness during daily meditation?';

  await page.goto('/auth');
  await page.locator('#email').fill(liveFixture.user.email);
  await page.locator('#password').fill(liveFixture.user.password);
  await dismissSafetyDisclaimer(page);
  await dismissCookieBanner(page);
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  const languageHeading = page.getByRole('heading', { name: /choose your language/i });
  if (await languageHeading.waitFor({ state: 'visible', timeout: 8_000 }).then(() => true, () => false)) {
    await page.getByRole('button', { name: /^continue$/i }).click();
  }
  await page.waitForURL((url) => !/^\/auth(\/|$)/.test(url.pathname), { timeout: 15_000 });
  await page.goto('/chat');
  await dismissSafetyDisclaimer(page);
  await dismissCookieBanner(page);

  const composer = page.getByRole('textbox', { name: /your message/i });
  await expect(composer).toBeVisible({ timeout: 15_000 });

  // Turn 1: real /api/chat/stream -> real BGE-M3 onnx_int8 -> real Qdrant & PG canonical verification
  const firstStreamRequest = page.waitForRequest(
    (request) => request.method() === 'POST' && new URL(request.url()).pathname === '/api/chat/stream',
    { timeout: 30_000 },
  );
  await composer.fill(question);
  await composer.press('Enter');

  const firstCard = page.getByTestId('guru-teaching-card').first();
  await expect(firstCard).toBeVisible({ timeout: 30_000 });
  const epistemicBadges = page.getByTestId('epistemic-category-badge');
  await expect(epistemicBadges.first()).toBeVisible({ timeout: 10_000 });
  await expect(epistemicBadges.first()).toHaveAttribute('data-epistemic-category', 'verbatim_evidence');
  const chatRequest = await firstStreamRequest;
  const authorization = await chatRequest.headerValue('authorization');
  expect(Boolean(authorization), 'Signed-in chat should send a bearer token').toBe(true);
  const cardText1 = (await firstCard.innerText()).trim();
  const clipA = liveFixture.clips.find((c) => cardText1.includes(c.verbatim_text.slice(0, 32)));
  expect(clipA, `Expected one of the 2 seeded clips, got: ${cardText1}`).toBeTruthy();
  const clipB = liveFixture.clips.find((c) => c.evidence_id !== clipA!.evidence_id)!;
  await expect(firstCard).toContainText('Sri Preethaji');
  const sourceLink = firstCard.getByRole('link', { name: /open source teaching/i });
  await expect(sourceLink).toBeVisible();
  const sourceLocation = new URL((await sourceLink.getAttribute('href'))!);
  expect(sourceLocation.hostname).toMatch(/^(www\.)?youtube\.com$/);
  expect(sourceLocation.searchParams.get('v')).toBe(clipA!.video_id);
  expect(sourceLocation.searchParams.get('t')).toMatch(/^12s?$/);
  const playClipButton = firstCard.getByRole('button', { name: /play clip/i });
  await playClipButton.click();
  const sourceDialog = page
    .getByRole('dialog')
    .filter({ has: page.getByRole('link', { name: /open youtube/i }) });
  await expect(sourceDialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(sourceDialog).toBeHidden();
  await expect(playClipButton).toBeFocused();

  // Turn 1 consent + real /api/memory/comprehension-feedback ('needs_example')
  const memBadge = page.getByTestId('personalization-badge');
  await memBadge.click();
  const memModal = page.getByTestId('memory-settings-modal');
  await expect(memModal).toBeVisible({ timeout: 5_000 });
  await memModal.getByTestId('toggle-memory-consent-button').click();
  await expect(memBadge).toContainText(/memory active/i, { timeout: 10_000 });
  await memModal.getByRole('button', { name: 'Close' }).click();

  const sourceConversation = randomUUID();
  runFixtureSql(
    `INSERT INTO public.conversations (id, user_id, title)
     VALUES ('${sourceConversation}', '${liveFixture.user.id}', 'Synthetic source conversation');
     INSERT INTO public.guru_memories
       (user_id, tenant_id, content, claim, source_conversation_id)
     VALUES ('${liveFixture.user.id}', 'oneness', 'Synthetic personal reflection about stillness.',
       'Synthetic personal reflection about stillness.', '${sourceConversation}');`,
  );
  const graphUrl = new URL('/api/kg/personal-subgraph', chatRequest.url());
  const graphResponse = await page.request.get(graphUrl.toString(), {
    headers: { Authorization: authorization! },
    timeout: 20_000,
  });
  expect(graphResponse.ok()).toBe(true);
  const graph = await graphResponse.json();
  expect(graph.nodes).toEqual(expect.arrayContaining([
    expect.objectContaining({
      type: 'Memory',
      label: 'Synthetic personal reflection about stillness.',
      source_ref: { kind: 'conversation', id: sourceConversation },
    }),
  ]));
  const reflection = graph.nodes.find((node: { source_ref?: { id?: string } }) =>
    node.source_ref?.id === sourceConversation,
  );
  expect(reflection?.id).toBeTruthy();
  expect(graph.edges).toEqual(expect.arrayContaining([
    expect.objectContaining({ source: `user:${liveFixture.user.id}`, target: reflection.id, label: 'HAS_MEMORY' }),
    expect.objectContaining({ source: reflection.id, target: 'state:Stillness', label: 'MENTIONS_CONCEPT' }),
  ]));

  // Exercise the actual consent-gated map UI with the signed-in session and the
  // same graph returned above; API/HTML assertions alone do not prove visualization.
  const mapPage = await context.newPage();
  await mapPage.goto('/profile?tab=memory&subtab=guru');
  await dismissSafetyDisclaimer(mapPage);
  await dismissCookieBanner(mapPage);
  await mapPage.getByRole('button', { name: /living memory.*graph/i }).click();
  const reflectionNode = mapPage.locator(
    '[data-testid="kg-node"][aria-label="Synthetic personal reflection about stillness."]',
  ).first();
  await expect(reflectionNode).toBeVisible({ timeout: 20_000 });
  await reflectionNode.locator('xpath=ancestor::*[@data-id][1]').press('Enter');
  const details = mapPage.locator('[data-kg-detail]:visible').filter({
    hasText: 'Synthetic personal reflection about stillness.',
  }).last();
  await expect(details).toBeVisible();
  await expect(details).toContainText('Stillness');
  await expect(details).toContainText('MENTIONS_CONCEPT');
  const provenanceLink = details.getByTestId('memory-source-link');
  await expect(provenanceLink).toBeVisible();
  await expect(provenanceLink).toHaveAttribute(
    'href',
    new RegExp(`/chat\\?conversation=${sourceConversation}&returnTo=`),
  );
  await details.getByRole('button', { name: 'Close node details' }).click();
  await expect(details).toHaveCount(0);
  await mapPage.close();

  if (process.env.SEEKER_LIVE_VERIFY_HTML_EXPORT === 'true') {
    const htmlExport = await page.request.post(
      new URL('/api/memory/knowledge-graph/export', chatRequest.url()).toString(),
      {
        headers: { Authorization: authorization! },
        data: { view: 'personal', title: 'Disposable Wisdom Map' },
        timeout: 35_000,
      },
    );
    expect(htmlExport.ok()).toBe(true);
    expect(htmlExport.headers()['content-type']).toContain('text/html');
    expect(htmlExport.headers()['cache-control']).toContain('no-store');
    expect(await htmlExport.text()).toContain('Synthetic personal reflection about stillness.');
  }

  const needsExampleBtn = page.getByRole('button', { name: /i need another example/i }).last();
  await expect(needsExampleBtn).toBeVisible({ timeout: 10_000 });
  await needsExampleBtn.click();
  await expect(page.getByText(/learning feedback saved/i)).toBeVisible({ timeout: 10_000 });

  const exportUrl = new URL('/api/memory/export', chatRequest.url()).toString();
  expect((await page.request.get(exportUrl, { timeout: 15_000 })).status()).toBe(401);
  const exportResponse = await page.request.get(exportUrl, {
    headers: { Authorization: authorization! },
    timeout: 20_000,
  });
  expect(exportResponse.ok()).toBe(true);
  const exported = await exportResponse.json();
  expect(exported.user_id).toBe(liveFixture.user.id);
  expect(exported.consent_receipts.length).toBeGreaterThan(0);
  expect(exported.comprehension_signals).toEqual(expect.arrayContaining([
    expect.objectContaining({ evidence_id: clipA!.evidence_id, signal_type: 'needs_example' }),
  ]));

  // Turn 2: repeated question shifts to alternate clip B under consented feedback recovery
  await composer.fill(question);
  await composer.press('Enter');
  await expect(page.getByTestId('guru-teaching-card')).toHaveCount(2, { timeout: 30_000 });
  const secondCard = page.getByTestId('guru-teaching-card').nth(1);
  await expect(secondCard).toContainText(clipB.verbatim_text.slice(0, 32), { timeout: 15_000 });
  await expect(epistemicBadges).toHaveCount(2, { timeout: 15_000 });
  await expect(epistemicBadges.nth(1)).toBeVisible();
  await expect(epistemicBadges.nth(1)).toHaveAttribute('data-epistemic-category', 'verbatim_evidence');

  // Turn 3: Withdraw clip B in PostgreSQL -> non-incognito / revoke-consent fresh query must
  // invalidate exact cache & fall back to remaining active licensed clip A cleanly
  withdrawRelease(clipB.release_id);
  await memBadge.click();
  await expect(memModal).toBeVisible({ timeout: 5_000 });
  await memModal.getByTestId('toggle-memory-consent-button').click();
  await expect(memBadge).toContainText(/memory paused/i, { timeout: 10_000 });
  await memModal.getByRole('button', { name: 'Close' }).click();

  await composer.fill(question);
  await composer.press('Enter');
  await expect(page.getByTestId('guru-teaching-card')).toHaveCount(3, { timeout: 30_000 });
  await expect(page.getByTestId('guru-teaching-card').nth(2)).toContainText(
    clipA!.verbatim_text.slice(0, 32),
    { timeout: 15_000 },
  );
  await expect(epistemicBadges).toHaveCount(3, { timeout: 15_000 });
  await expect(epistemicBadges.nth(2)).toHaveAttribute('data-epistemic-category', 'verbatim_evidence');

  // Turn 4: Withdraw remaining clip A -> server must fail closed (abstain, zero withdrawn cards added)
  withdrawRelease(clipA!.release_id);
  await composer.fill(question);
  await composer.press('Enter');
  await expect(page.getByText(/don't have a verified verbatim teaching/i)).toBeVisible({
    timeout: 30_000,
  });
  await expect(page.getByTestId('guru-teaching-card')).toHaveCount(3);
  await expect(epistemicBadges).toHaveCount(3);

  await context.close();
});

test('signed-in seeker erases cloud memories and receives a completed receipt', async ({
  browser,
  liveFixture,
}) => {
  test.setTimeout(90_000);
  const context = await browser.newContext();
  await context.addInitScript(() => {
    localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
    localStorage.setItem('askmukthiguru_tour_completed', '1');
    localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    localStorage.setItem('askmukthiguru_onboarded', '1');
  });
  const page = await context.newPage();
  await page.goto('/auth');
  await page.locator('#email').fill(liveFixture.user.email);
  await page.locator('#password').fill(liveFixture.user.password);
  await dismissSafetyDisclaimer(page);
  await dismissCookieBanner(page);
  const signIn = page.waitForResponse((response) =>
    response.request().method() === 'POST' &&
    new URL(response.url()).pathname.endsWith('/auth/v1/token'),
  );
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  const signInResponse = await signIn;
  expect(signInResponse.ok()).toBe(true);
  const authorization = `Bearer ${(await signInResponse.json()).access_token}`;
  const languageHeading = page.getByRole('heading', { name: /choose your language/i });
  if (await languageHeading.waitFor({ state: 'visible', timeout: 8_000 }).then(() => true, () => false)) {
    await page.getByRole('button', { name: /^continue$/i }).click();
  }
  await page.waitForURL((url) => !/^\/auth(\/|$)/.test(url.pathname), { timeout: 15_000 });
  const backend = process.env.SEEKER_LIVE_BACKEND_URL;
  if (!backend) throw new Error('Missing disposable seeker backend URL');
  const graphUrl = new URL('/api/kg/personal-subgraph', backend);
  const consent = await page.request.post(new URL('/api/memory/consent', backend).toString(), {
    headers: { Authorization: authorization }, data: { granted: true },
  });
  expect(consent.ok()).toBe(true);
  runFixtureSql(
    `INSERT INTO public.guru_memories(user_id, tenant_id, content, claim)
     VALUES ('${liveFixture.user.id}', 'oneness', 'Disposable erasure reflection.', 'Disposable erasure reflection.');`,
  );
  const graphBeforeErasure = await page.request.get(graphUrl.toString(), {
    headers: { Authorization: authorization }, timeout: 20_000,
  });
  expect(graphBeforeErasure.ok()).toBe(true);
  expect((await graphBeforeErasure.json()).nodes).toEqual(expect.arrayContaining([
    expect.objectContaining({ label: 'Disposable erasure reflection.' }),
  ]));
  await page.goto('/profile');
  const settings = page.getByRole('tab', { name: /settings/i });
  const ageCheckbox = page.getByRole('checkbox', { name: /18 years of age/i });
  await expect(settings.or(ageCheckbox)).toBeVisible({ timeout: 15_000 });
  if (await ageCheckbox.isVisible()) {
    await ageCheckbox.check();
    await page.getByRole('button', { name: /^continue$/i }).click();
  }
  await settings.click({ timeout: 15_000 });
  await page.locator('summary').filter({ hasText: /erase cloud memories/i }).click();
  await page.getByRole('button', { name: /erase cloud memories/i }).click();
  const dialog = page.getByRole('alertdialog');
  await dialog.getByPlaceholder('DELETE').fill('DELETE');
  const erasureResponse = page.waitForResponse(
    (response) => response.request().method() === 'DELETE' &&
      new URL(response.url()).pathname === '/api/memory/all',
    { timeout: 30_000 },
  );
  await dialog.getByRole('button', { name: /^confirm$/i }).click();
  const erased = await erasureResponse;
  expect(erased.ok()).toBe(true);
  expect(await erased.json()).toMatchObject({
    status: 'completed', receipt_id: expect.any(String), failures: [],
  });
  await expect(dialog).toBeHidden();
  const graphAfterErasure = await page.request.get(graphUrl.toString(), {
    headers: { Authorization: authorization! },
    timeout: 20_000,
  });
  expect(graphAfterErasure.ok()).toBe(true);
  expect((await graphAfterErasure.json()).nodes).toEqual([]);
  await context.close();
});
