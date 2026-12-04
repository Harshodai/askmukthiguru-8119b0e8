/** Real browser → FastAPI router → disposable PostgREST withdrawal journey. */
import { randomUUID } from 'node:crypto';
import { expect, test } from '@playwright/test';
import { discoverLocalSupabaseConfig, dismissCookieBanner, dismissSafetyDisclaimer } from './support';

test.skip(process.env.LEARNING_PATH_DISPOSABLE_BROWSER !== '1', 'Opt-in disposable browser stack only');
test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

function requireLoopbackBackend(): string {
  const value = process.env.LEARNING_PATH_BACKEND_URL;
  if (!value) throw new Error('Set LEARNING_PATH_BACKEND_URL to the disposable local API.');
  const url = new URL(value);
  if (!['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)) {
    throw new Error('The real learning-path browser journey only permits a loopback API.');
  }
  return url.origin;
}

test('signed mobile learner opens a reviewed path and loses its sources after withdrawal', async ({ page }) => {
  const backendUrl = requireLoopbackBackend();
  const { supabaseUrl, anonKey, serviceRoleKey } = discoverLocalSupabaseConfig();
  const authOrigin = new URL(supabaseUrl);
  if (![54321, 55321].includes(Number(authOrigin.port))
    || Number(process.env.LEARNING_PATH_AUTH_PORT) !== Number(authOrigin.port)) {
    throw new Error('Use the approved local Supabase Auth port and match LEARNING_PATH_AUTH_PORT.');
  }
  const fixtureKey = process.env.LEARNING_PATH_FIXTURE_SECRET;
  if (fixtureKey !== 'learning-path-browser-fixture-only') {
    throw new Error('Set the disposable learning-path fixture key for this opt-in test.');
  }
  const fixtureResponse = await page.request.get(`${backendUrl}/__test/fixture`, {
    headers: { 'X-Learning-Fixture-Key': fixtureKey },
  });
  expect(fixtureResponse.ok()).toBe(true);
  const fixture = await fixtureResponse.json() as {
    path_id: string;
    title: string;
    source_titles: string[];
    source_urls: string[];
    synthetic: boolean;
  };
  expect(fixture.synthetic).toBe(true);
  expect(fixture.source_urls.every((url) => new URL(url).hostname === 'example.invalid')).toBe(true);

  const credentials = { email: `learning-${randomUUID()}@gmail.com`, password: randomUUID() };
  const adminHeaders = { apikey: serviceRoleKey, Authorization: `Bearer ${serviceRoleKey}` };
  const created = await page.request.post(`${supabaseUrl}/auth/v1/admin/users`, {
    headers: adminHeaders,
    data: {
      ...credentials,
      email_confirm: true,
      user_metadata: { age_confirmed: true, onboarding_completed: true },
    },
  });
  expect(created.status()).toBe(200);
  const user = await created.json();
  const learningPathRequests: string[] = [];
  page.on('request', (request) => {
    if (request.url().includes('/api/learning-paths')) learningPathRequests.push(request.url());
  });

  try {
    const signedIn = await page.request.post(`${supabaseUrl}/auth/v1/token?grant_type=password`, {
      headers: { apikey: anonKey },
      data: credentials,
    });
    expect(signedIn.ok()).toBe(true);
    const session = await signedIn.json();
    // Keep the real local Auth user/session shape while replacing only its
    // bearer with a short-lived JWT signed by the disposable backend fixture.
    // The backend has no route to hosted Auth or a hosted database.
    const fixtureTokenResponse = await page.request.post(`${backendUrl}/__test/session/${user.id}`, {
      headers: { 'X-Learning-Fixture-Key': fixtureKey },
    });
    expect(fixtureTokenResponse.ok()).toBe(true);
    session.access_token = (await fixtureTokenResponse.json()).access_token;
    session.expires_in = 300;
    session.expires_at = Math.floor(Date.now() / 1000) + 300;
    const storageKey = `sb-${new URL(supabaseUrl).hostname.split('.')[0]}-auth-token`;
    await page.addInitScript(({ key, authSession }) => {
      localStorage.setItem(key, JSON.stringify(authSession));
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
    }, { key: storageKey, authSession: session });

    await page.goto('/learning-paths');
    await dismissSafetyDisclaimer(page);
    await dismissCookieBanner(page);
    await page.getByRole('button', { name: fixture.title }).tap();
    await expect(page.getByRole('heading', { name: fixture.title })).toBeVisible();
    await expect(page.getByText('Synthetic prerequisite rationale for this fixture.')).toBeVisible();
    for (const sourceTitle of fixture.source_titles) {
      await expect(page.getByRole('heading', { name: sourceTitle })).toBeVisible();
    }
    const sourceLinks = page.getByRole('link', { name: /open source teaching/i });
    await expect(sourceLinks).toHaveCount(fixture.source_urls.length);
    await expect(sourceLinks.nth(1)).toHaveAttribute('href', fixture.source_urls[1]);

    const withdrawn = await page.request.post(`${backendUrl}/__test/withdraw`, {
      headers: { 'X-Learning-Fixture-Key': fixtureKey },
    });
    expect(withdrawn.ok()).toBe(true);
    await page.getByRole('button', { name: /refresh source availability/i }).tap();
    await expect(page.getByText(/this path is no longer available/i)).toBeVisible();
    await expect(page.getByRole('link', { name: /open source teaching/i })).toHaveCount(0);
    expect(learningPathRequests.length).toBeGreaterThanOrEqual(3);
    expect(learningPathRequests.every((url) => new URL(url).origin === backendUrl)).toBe(true);
  } finally {
    await page.request.delete(`${supabaseUrl}/auth/v1/admin/users/${user.id}`, { headers: adminHeaders });
  }
});
