/** Authenticated mobile progress loop through the real router and disposable stores. */
import { randomUUID } from 'node:crypto';
import { expect, test } from '@playwright/test';
import { discoverLocalSupabaseConfig, dismissCookieBanner, dismissSafetyDisclaimer } from './support';

test.skip(process.env.LEARNING_PATH_PROGRESS_DISPOSABLE_BROWSER !== '1', 'Opt-in disposable browser stack only');
test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

function requireLoopbackBackend(): string {
  const value = process.env.LEARNING_PATH_BACKEND_URL;
  if (!value) throw new Error('Set LEARNING_PATH_BACKEND_URL to the disposable local API.');
  const url = new URL(value);
  if (!['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)) {
    throw new Error('The progress browser journey only permits a loopback API.');
  }
  return url.origin;
}

test('learner progress persists after reload and disappears when memory consent is revoked', async ({ page }) => {
  const backendUrl = requireLoopbackBackend();
  const { supabaseUrl, anonKey, serviceRoleKey } = discoverLocalSupabaseConfig();
  const authPort = Number(new URL(supabaseUrl).port);
  if (![54321, 55321].includes(authPort) || Number(process.env.LEARNING_PATH_AUTH_PORT) !== authPort) {
    throw new Error('Use the approved local Supabase Auth port and match LEARNING_PATH_AUTH_PORT.');
  }
  const fixtureKey = process.env.LEARNING_PATH_FIXTURE_SECRET;
  if (fixtureKey !== 'learning-path-browser-fixture-only') {
    throw new Error('Set the disposable learning-path fixture key for this opt-in test.');
  }
  const fixtureHeaders = { 'X-Learning-Fixture-Key': fixtureKey };
  const fixtureResponse = await page.request.get(`${backendUrl}/__test/fixture`, { headers: fixtureHeaders });
  expect(fixtureResponse.ok()).toBe(true);
  const fixture = await fixtureResponse.json() as {
    path_id: string;
    title: string;
    source_titles: string[];
    synthetic: boolean;
  };
  expect(fixture.synthetic).toBe(true);

  // The user is real local-Auth identity; progress must be bound to this user's JWT.
  const credentials = { email: `learning-progress-${randomUUID()}@gmail.com`, password: randomUUID() };
  const adminHeaders = { apikey: serviceRoleKey, Authorization: `Bearer ${serviceRoleKey}` };
  const created = await page.request.post(`${supabaseUrl}/auth/v1/admin/users`, {
    headers: adminHeaders,
    data: { ...credentials, email_confirm: true, user_metadata: { age_confirmed: true, onboarding_completed: true } },
  });
  expect(created.status()).toBe(200);
  const user = await created.json() as { id: string };

  try {
    const signedIn = await page.request.post(`${supabaseUrl}/auth/v1/token?grant_type=password`, {
      headers: { apikey: anonKey },
      data: credentials,
    });
    expect(signedIn.ok()).toBe(true);
    const session = await signedIn.json();
    const tokenHeader = JSON.parse(Buffer.from(session.access_token.split('.')[0], 'base64url').toString()) as { alg: string };
    expect(['ES256', 'RS256']).toContain(tokenHeader.alg);
    const storageKey = `sb-${new URL(supabaseUrl).hostname.split('.')[0]}-auth-token`;
    await page.addInitScript(({ key, authSession }) => {
      localStorage.setItem(key, JSON.stringify(authSession));
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
    }, { key: storageKey, authSession: session });

    // Fixture-only: grant a current consent receipt. Progress writes are rejected by
    // the DB trigger unless the newest receipt is granted, so this is the precondition.
    const consented = await page.request.post(`${backendUrl}/__test/consent/${user.id}?granted=true`, {
      headers: fixtureHeaders,
    });
    expect(consented.ok()).toBe(true);
    const requested: string[] = [];
    page.on('request', (request) => {
      if (request.url().includes('/api/learning-paths')) requested.push(request.url());
    });

    await page.goto('/learning-paths');
    await dismissSafetyDisclaimer(page);
    await dismissCookieBanner(page);
    await page.getByRole('button', { name: fixture.title }).tap();
    await expect(page.getByRole('heading', { name: fixture.title })).toBeVisible();
    await expect(page.getByText('0 of 2 teachings complete')).toBeVisible();
    const progressUrl = `${backendUrl}/api/learning-paths/${fixture.path_id}/progress`;
    const recorded = page.waitForResponse((response) =>
      response.url() === progressUrl && response.request().method() === 'POST',
    );
    await page.getByRole('button', { name: /mark teaching complete/i }).first().tap();
    const accepted = await recorded;
    expect(accepted.status()).toBe(201);
    await expect(page.getByText('1 of 2 teachings complete')).toBeVisible();

    await page.reload();
    await page.getByRole('button', { name: fixture.title }).tap();
    await expect(page.getByText('1 of 2 teachings complete')).toBeVisible();
    await expect(page.getByRole('button', { name: /completed · mark as not complete/i }).first()).toHaveAttribute('aria-pressed', 'true');

    // Revocation appends a newer, ungranted receipt; the real API must then hide
    // stored progress and block new writes (privacy guarantee, not a UI-only state).
    const revoked = await page.request.post(`${backendUrl}/__test/consent/${user.id}?granted=false`, {
      headers: fixtureHeaders,
    });
    expect(revoked.ok()).toBe(true);
    await page.getByRole('button', { name: /refresh source availability/i }).tap();
    // Why (stale spec, UI is right): d0b22e50a deliberately hides the count while
    // consent is off (src/test/LearningPaths.test.tsx asserts it); a "0 of 2"
    // would falsely read as "you completed nothing" rather than "not stored".
    await expect(page.getByText(/teachings complete/i)).toHaveCount(0);
    await expect(page.getByText(/turn on memory consent to save learning progress/i)).toBeVisible();
    await expect(page.getByRole('button', { name: /mark teaching complete/i }).first()).toBeDisabled();
    const replay = await page.request.post(progressUrl, {
      headers: { Authorization: `Bearer ${session.access_token}` },
      data: accepted.request().postDataJSON(),
    });
    expect(replay.status()).toBe(403);
    expect(await replay.json()).toEqual({ detail: 'Active learning consent is required' });
    expect(requested.length).toBeGreaterThanOrEqual(5);
    expect(requested.every((url) => new URL(url).origin === backendUrl)).toBe(true);
  } finally {
    await page.request.delete(`${supabaseUrl}/auth/v1/admin/users/${user.id}`, { headers: adminHeaders });
  }
});
