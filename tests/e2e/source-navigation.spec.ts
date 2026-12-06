/** Fixture-backed browser coverage; no real corpus or provider is exercised. */
import { test, expect, type Page } from '@playwright/test';
import { dismissSafetyDisclaimer, dismissCookieBanner } from './support';

async function openFixtureAnswer(page: Page) {
  await page.addInitScript(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('askmukthiguru_tour_completed', '1');
    localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
  });
  await page.route('**/api/**', (route) => route.abort());
  await page.route('**/realtime/v1/**', (route) => route.abort());
  await page.route('**/supabase.co/**', (route) => route.abort());
  await page.route(/\/api\/chat\/stream/, (route) => route.fulfill({
    status: 200,
    contentType: 'text/event-stream',
    body: [
      'event: message\n',
      `data: ${JSON.stringify({ content: 'First fixture teaching [1]. Second fixture teaching [2].' })}\n\n`,
      'event: done\n',
      `data: ${JSON.stringify({ intent: 'FACTUAL', grounding_state: 'grounded', citations_verified: true,
        verification: { passed: true, direct: true }, citations: [
          { url: 'https://example.com/first', title: 'First fixture source', quote: 'First fixture teaching' },
          { url: 'https://example.com/second', title: 'Second fixture source', quote: 'Second fixture teaching' },
        ] })}\n\n`,
      'data: [DONE]\n\n',
    ].join(''),
  }));
  await page.goto('/chat', { waitUntil: 'domcontentloaded' });
  await dismissSafetyDisclaimer(page);
  await dismissCookieBanner(page);
  const box = page.getByRole('textbox', { name: /your message/i });
  await box.fill('Show me two fixture teachings');
  await box.press('Enter');
  await expect(page.getByRole('button', { name: /^citation 2: second fixture source$/i })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByRole('button', { name: /copy response/i })).toBeVisible();
  await page.waitForTimeout(1000);
}

test('keyboard activation of second citation opens and focuses its source', async ({ page }) => {
  await openFixtureAnswer(page);
  const marker = page.getByRole('button', { name: /^citation 2: second fixture source$/i });
  await marker.focus();
  await marker.press('Enter');
  const source = page.getByRole('link', { name: /open source 2/i });
  await expect(source).toBeVisible();
  await expect(source).toHaveAttribute('href', 'https://example.com/second');
  await expect(source).toBeFocused();
});

test.describe('touch interaction', () => {
  test.use({ hasTouch: true, isMobile: true, reducedMotion: 'reduce', viewport: { width: 390, height: 844 } });
  test.skip(({ browserName }) => browserName === 'firefox', 'Firefox lacks mobile emulation.');

  test('mobile activation of second citation opens and focuses its source', async ({ page }) => {
    await openFixtureAnswer(page);
    await page.getByRole('button', { name: /^citation 2: second fixture source$/i }).tap();
    const source = page.getByRole('link', { name: /open source 2/i });
    await expect(source).toBeVisible();
    await expect(source).toHaveAttribute('href', 'https://example.com/second');
    await expect(source).toBeFocused();
  });
});
