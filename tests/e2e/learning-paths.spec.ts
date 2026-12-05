/** Local Supabase Auth with synthetic learning-path API responses. */
import { randomUUID } from 'node:crypto';
import { expect, test } from '@playwright/test';
import { discoverLocalSupabaseConfig, dismissCookieBanner, dismissSafetyDisclaimer } from './support';

test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

test('mobile learner opens a reviewed path and sees withdrawal without stale sources', async ({ page }) => {
  const { supabaseUrl, anonKey, serviceRoleKey } = discoverLocalSupabaseConfig();
  const credentials = { email: `learner-${randomUUID()}@gmail.com`, password: randomUUID() };
  const adminHeaders = { apikey: serviceRoleKey, Authorization: `Bearer ${serviceRoleKey}` };
  const created = await page.request.post(`${supabaseUrl}/auth/v1/admin/users`, {
    headers: adminHeaders,
    data: { ...credentials, email_confirm: true, user_metadata: { age_confirmed: true, onboarding_completed: true } },
  });
  expect(created.status()).toBe(200);
  const user = await created.json();
  try {
    const signedIn = await page.request.post(`${supabaseUrl}/auth/v1/token?grant_type=password`, {
      headers: { apikey: anonKey }, data: credentials,
    });
    expect(signedIn.ok()).toBe(true);
    const session = await signedIn.json();
    const storageKey = `sb-${new URL(supabaseUrl).hostname.split('.')[0]}-auth-token`;
    await page.addInitScript(({ storageKey, session }) => {
      localStorage.setItem(storageKey, JSON.stringify(session));
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
    }, { storageKey, session });
    const path = { path_id: 'fixture-path', title: 'Attention', steps: [
      { evidence_id: 'a', source_title: 'First source', source_url: 'https://example.com/a', prerequisites: [] },
      { evidence_id: 'b', source_title: 'Second source', source_url: 'https://example.com/b', prerequisites: [{ evidence_id: 'a', explanation: 'Builds on the first teaching.' }] },
    ] };
    let detail = 0;
    await page.route('**/api/learning-paths**', async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith('/fixture-path')) {
        detail += 1;
        await route.fulfill(detail === 1 ? { json: path } : { status: 404, json: { detail: 'Path unavailable' } });
      } else await route.fulfill({ json: { paths: [path], offset: 0, limit: 20, next_offset: null } });
    });
    await page.goto('/learning-paths');
    await dismissSafetyDisclaimer(page);
    await dismissCookieBanner(page);
    await page.getByRole('button', { name: /attention/i }).tap();
    await expect(page.getByText('Builds on the first teaching.')).toBeVisible();
    await expect(page.getByRole('link', { name: /open source teaching/i }).nth(1)).toHaveAttribute('href', 'https://example.com/b');
    await page.getByRole('button', { name: /refresh source availability/i }).tap();
    await expect(page.getByText(/no longer available/i)).toBeVisible();
    await expect(page.getByRole('link', { name: /open source teaching/i })).toHaveCount(0);
  } finally {
    await page.request.delete(`${supabaseUrl}/auth/v1/admin/users/${user.id}`, { headers: adminHeaders });
  }
});
