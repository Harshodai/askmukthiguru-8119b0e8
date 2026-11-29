/**
 * Workstream 1 — Seeker Authenticated Browser Acceptance (Desktop + Mobile viewports).
 *
 * Real local services:
 *   - Built Vite React bundle (127.0.0.1:4173) with service workers blocked
 *   - Local Supabase Auth + Postgres REST (127.0.0.1:54321) via real /auth UI sign-in
 *
 * Test substitutes (route fixtures, zero paid LLM calls):
 *   - /api/chat/stream, /api/jobs/*, /api/capabilities, /api/memory/*, /api/profile, /api/teachings/tips
 */
import { test as base, expect, type Page } from '@playwright/test';
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import { dismissCookieBanner, dismissSafetyDisclaimer } from './support';

interface SupabaseConfig {
  supabaseUrl: string;
  anonKey: string;
  serviceRoleKey: string;
}

interface SyntheticUser {
  id: string;
  email: string;
  password: string;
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
    throw new Error('Cannot discover local Supabase config. Start local Supabase first.');
  }
  const json = JSON.parse(out.stdout.slice(out.stdout.indexOf('{')));
  return {
    supabaseUrl: String(json.API_URL).replace(/\/$/, ''),
    anonKey: String(json.ANON_KEY),
    serviceRoleKey: String(json.SERVICE_ROLE_KEY),
  };
}

function adminHeaders(cfg: SupabaseConfig): Record<string, string> {
  return {
    apikey: cfg.serviceRoleKey,
    Authorization: `Bearer ${cfg.serviceRoleKey}`,
    'Content-Type': 'application/json',
  };
}

async function createSyntheticUser(cfg: SupabaseConfig, prefix: string): Promise<SyntheticUser> {
  const email = `${prefix}-${randomUUID().replace(/-/g, '').slice(0, 12)}@gmail.com`;
  const res = await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users`, {
    method: 'POST',
    headers: adminHeaders(cfg),
    body: JSON.stringify({
      email,
      password: PASSWORD,
      email_confirm: true,
      user_metadata: { onboarding_completed: true, preferred_language: 'en' },
    }),
  });
  if (!res.ok) throw new Error(`createSyntheticUser failed: ${res.status} ${await res.text()}`);
  const data = await res.json();
  return { id: data.id as string, email, password: PASSWORD };
}

async function deleteSyntheticUser(cfg: SupabaseConfig, userId: string): Promise<void> {
  await fetch(`${cfg.supabaseUrl}/auth/v1/admin/users/${userId}`, {
    method: 'DELETE',
    headers: adminHeaders(cfg),
  }).catch(() => undefined);
}

async function signInViaAuthUI(page: Page, email: string, password: string): Promise<void> {
  await page.goto('/auth');
  await page.locator('#email').fill(email);
  await page.locator('#password').fill(password);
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
  await expect(page.getByRole('textbox', { name: /your message/i })).toBeVisible({ timeout: 10_000 });
}

const test = base.extend<{ seekerFixture: { cfg: SupabaseConfig; user: SyntheticUser } }>({
  seekerFixture: [
    async ({}, use) => {
      const cfg = discoverSupabaseConfig();
      const user = await createSyntheticUser(cfg, 'seeker-acc');
      await use({ cfg, user });
      await deleteSyntheticUser(cfg, user.id);
    },
    { scope: 'worker' },
  ],
});

test.use({ serviceWorkers: 'block' });

test.describe('Seeker Authenticated Acceptance', () => {
  test('auth flow, citation coordinates, stream interrupt & recovery, temporary chat, and consent', async ({
    browser,
    seekerFixture,
    isMobile,
  }) => {
    test.setTimeout(120_000);
    const context = await browser.newContext();
    await context.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
      localStorage.setItem('askmukthiguru_onboarded', '1');
    });
    const page = await context.newPage();

    let memoryConsentState = false;
    const consentWrites: boolean[] = [];
    const comprehensionRequests: Array<{
      evidence_id: string;
      signal: string;
      incognito: boolean;
      persisted_to_memory: boolean;
    }> = [];
    let streamCount = 0;
    let abortedStreams = 0;
    let incognitoSawStrictIsolation = false;

    await page.route(/\/api\/capabilities/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          ready: true,
          capabilities: {
            features: {
              comprehension_feedback: 'available',
              serene_mind: 'available',
              guided_meditation: 'available',
              text_attachments: 'unavailable',
              document_attachments: 'unavailable',
              image_attachments: 'unavailable',
              audio_attachments: 'unavailable',
              video_attachments: 'unavailable',
              ocr: 'unavailable',
              voice_input: 'unavailable',
              google_sso: 'unavailable',
              push_notifications: 'unavailable',
              whatsapp: 'disabled_by_policy',
            },
          },
        }),
      });
    });

    await page.route(/\/api\/memory\/comprehension-feedback/, async (route) => {
      const payload = route.request().postDataJSON() as {
        evidence_id?: string;
        signal?: string;
        incognito?: boolean;
      };
      const persisted = memoryConsentState === true && !payload?.incognito;
      comprehensionRequests.push({
        evidence_id: String(payload?.evidence_id ?? ''),
        signal: String(payload?.signal ?? ''),
        incognito: Boolean(payload?.incognito),
        persisted_to_memory: persisted,
      });
      if (!persisted) {
        await route.fulfill({
          status: 403,
          contentType: 'application/json',
          body: JSON.stringify({
            detail: 'Memory consent is required',
            persisted_to_memory: false,
          }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          recorded: true,
          persisted_to_memory: true,
        }),
      });
    });

    await page.route(/\/api\/memory\/consent/, async (route) => {
      const req = route.request();
      if (req.method() === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ granted: memoryConsentState, has_consent: memoryConsentState }),
        });
        return;
      }
      if (req.method() === 'POST') {
        const body = req.postDataJSON() as { granted?: boolean; consent?: boolean };
        memoryConsentState = Boolean(body?.granted ?? body?.consent);
        consentWrites.push(memoryConsentState);
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ granted: memoryConsentState, status: 'recorded' }),
        });
        return;
      }
      await route.continue();
    });

    await page.route(/\/api\/memory(\?|$)/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ memories: [], total: 0 }),
      });
    });

    await page.route(/\/api\/teachings\/tips/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ tips: [], generated_at: new Date().toISOString(), expires_at: new Date().toISOString() }),
      });
    });

    await page.route(/\/api\/profile/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ preferred_language: 'en', codemix_preference: false, topics_of_interest: [] }),
      });
    });

    await page.route(/\/api\/chat\/stream/, async (route) => {
      streamCount += 1;
      const payload = route.request().postDataJSON() as {
        user_message?: string;
        incognito?: boolean;
        conversation_summary?: string;
        seeker_context?: string;
      };
      const msg = payload?.user_message ?? '';

      if (msg.includes('Interrupt')) {
        // Keep the stream pending until browser AbortController cancels it, or unblock after 25s.
        await new Promise<void>((resolve) => {
          const timer = setTimeout(resolve, 25_000);
          page.once('requestfailed', (req) => {
            if (req.url().includes('/api/chat/stream')) {
              abortedStreams += 1;
              clearTimeout(timer);
              resolve();
            }
          });
        });
        await route.abort('aborted').catch(() => undefined);
        return;
      }

      if (msg.includes('Temporary')) {
        incognitoSawStrictIsolation =
          payload?.incognito === true &&
          payload?.conversation_summary === undefined &&
          payload?.seeker_context === undefined;
      }

      const citation = {
        index: 1,
        evidence_id: 'ev-synthetic-1',
        source_span_id: 'ev-synthetic-1',
        source: 'Synthetic Stillness Discourse',
        title: 'Synthetic Stillness Discourse',
        speaker: 'Sri Preethaji',
        speaker_verified: true,
        url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
        playback_url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=65s',
        timestamp_seconds: 65,
        playback_start_seconds: 64.75,
        playback_end_seconds: 82.25,
        quote: 'Observation without inner division dissolves suffering.',
        text_snippet: 'Observation without inner division dissolves suffering.',
        caption_status: 'reviewed',
      };

      const answerText = msg.includes('Temporary')
        ? 'Temporary reflection response — never saved.'
        : msg.includes('Recovery')
          ? 'Recovery turn succeeded cleanly after interruption.'
          : 'Observation without inner division dissolves suffering.';

      const sse = [
        'event: status\ndata: Retrieving verified teachings\n\n',
        `event: message\ndata: ${JSON.stringify({ content: answerText })}\n\n`,
        `event: done\ndata: ${JSON.stringify({
          intent: 'QUERY',
          route_decision: 'first_person_bridge',
          grounding_state: 'grounded',
          citations_verified: true,
          verification: { passed: true, method: 'canonical_evidence', citations_verified: true, direct: true },
          citations: msg.includes('Temporary') ? [] : [citation],
        })}\n\n`,
        'data: [DONE]\n\n',
      ].join('');

      await route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        body: sse,
      });
    });

    try {
      // 1. Real Supabase /auth sign-in flow
      await signInViaAuthUI(page, seekerFixture.user.email, seekerFixture.user.password);

      // 2. Ask evidence-backed question, open citation, verify source + passage coordinates
      const composer = page.getByRole('textbox', { name: /your message/i });
      await composer.fill('How does observation dissolve suffering?');
      await composer.press('Enter');

      const teachingCard = page.getByTestId('guru-teaching-card').first();
      await expect(teachingCard).toBeVisible({ timeout: 10_000 });
      await expect(teachingCard).toContainText('Observation without inner division dissolves suffering.');
      await expect(teachingCard).toContainText('Sri Preethaji');
      await expect(teachingCard).toContainText('1:04');

      await teachingCard.getByRole('button', { name: /Play clip: Sri Preethaji at 1:04/i }).click();
      const modal = page.getByRole('dialog');
      await expect(modal).toBeVisible({ timeout: 5_000 });
      await expect(modal).toContainText('Synthetic Stillness Discourse');
      await expect(modal).toContainText('Sri Preethaji');
      await expect(modal).toContainText('Observation without inner division dissolves suffering.');
      const iframe = modal.locator('iframe');
      await expect(iframe).toHaveAttribute('src', /start=65&end=82/);
      await modal.getByRole('button', { name: 'Close' }).click();
      await expect(modal).toBeHidden({ timeout: 5_000 });

      // 3. Explicit follow-up + stream interruption + cancellation & recovery
      const chatComposer = page.getByRole('textbox', { name: /your message/i });
      await chatComposer.fill('Follow-up: how does stillness deepen awareness?');
      await chatComposer.press('Enter');
      await expect(page.getByTestId('guru-teaching-card')).toHaveCount(2, { timeout: 10_000 });

      await chatComposer.fill('Interrupt this streaming response please');
      await chatComposer.press('Enter');

      const stopBtn = page.getByRole('button', { name: /stop generating/i }).last();
      await expect(stopBtn).toBeVisible({ timeout: 5_000 });
      await stopBtn.click({ timeout: 10_000 });
      await expect(stopBtn).toBeHidden({ timeout: 5_000 });
      expect(abortedStreams).toBeGreaterThanOrEqual(1);

      await chatComposer.fill('Recovery check after stopping stream');
      await chatComposer.press('Enter');
      await expect(page.getByText('Recovery turn succeeded cleanly after interruption.')).toBeVisible({
        timeout: 10_000,
      });

      // 4. Temporary-chat behavior (desktop sidebar vs mobile sheet)
      if (isMobile) {
        await page.getByRole('button', { name: /open conversations/i }).click({ timeout: 10_000 });
        const mobileSheet = page.getByRole('dialog', { name: /open conversations/i });
        await expect(mobileSheet).toBeVisible({ timeout: 5_000 });
        await mobileSheet.getByRole('button', { name: /^explore$/i }).click({ timeout: 5_000 });
        await mobileSheet.getByRole('button', { name: /incognito/i }).click({ timeout: 5_000 });
      } else {
        await page.getByRole('button', { name: /new incognito chat/i }).click({ timeout: 10_000 });
      }

      await expect(page.getByTestId('temporary-chat-badge')).toBeVisible({ timeout: 5_000 });
      await page.getByRole('textbox', { name: /your message/i }).fill('Temporary reflection check');
      await page.getByRole('textbox', { name: /your message/i }).press('Enter');
      await expect(page.getByText('Temporary reflection response — never saved.')).toBeVisible({ timeout: 10_000 });
      expect(incognitoSawStrictIsolation).toBe(true);

      await page.reload();
      await dismissSafetyDisclaimer(page);
      await expect(page.getByText('Temporary reflection response — never saved.')).toHaveCount(0);

      // 5. Consent toggle verification + next-turn behavior (desktop + mobile)
      const memBadge = page.getByTestId('personalization-badge');
      await expect(memBadge).toBeVisible({ timeout: 5_000 });
      await expect(memBadge).toContainText(/memory paused/i);

      // Turn without consent first — ComprehensionFeedback is consent-gated (hidden while memory paused)
      await page.getByRole('textbox', { name: /your message/i }).fill('Turn before consent enabled');
      await page.getByRole('textbox', { name: /your message/i }).press('Enter');
      await expect(page.getByTestId('guru-teaching-card').first()).toBeVisible({ timeout: 10_000 });
      await expect(page.getByText(/was the first passage clear/i)).toHaveCount(0);
      await expect(page.getByRole('button', { name: /i need another example/i })).toHaveCount(0);
      await expect(page.getByRole('button', { name: /i understood it/i })).toHaveCount(0);

      // Ensure the memory badge remains visible and unclipped on narrow viewports with header actions present
      const badgeBox = await memBadge.boundingBox();
      const viewport = page.viewportSize();
      expect(badgeBox).not.toBeNull();
      if (badgeBox && viewport) {
        expect(badgeBox.x).toBeGreaterThanOrEqual(0);
        expect(badgeBox.x + badgeBox.width).toBeLessThanOrEqual(viewport.width);
      }

      // Enable consent via modal -> badge flips to Memory Active
      await memBadge.click();
      const memModal = page.getByTestId('memory-settings-modal');
      await expect(memModal).toBeVisible({ timeout: 5_000 });
      await memModal.getByTestId('toggle-memory-consent-button').click();
      await expect.poll(() => consentWrites.includes(true)).toBe(true);
      await expect(memBadge).toContainText(/memory active/i);
      await memModal.getByRole('button', { name: 'Close' }).click();
      await expect(memModal).toBeHidden({ timeout: 5_000 });

      // ComprehensionFeedback renders immediately once consent is active on a grounded reply
      const compLegend = page.getByText(/was the first passage clear/i);
      await expect(compLegend).toBeVisible({ timeout: 5_000 });
      const compFeedbackVisible = await compLegend.isVisible();
      expect(compFeedbackVisible).toBe(true);

      const needsExampleBtn = page.getByRole('button', { name: /i need another example/i });
      await expect(needsExampleBtn).toBeVisible({ timeout: 5_000 });
      await needsExampleBtn.click();
      await expect(needsExampleBtn).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByText(/learning feedback saved/i)).toBeVisible({ timeout: 5_000 });
      expect(comprehensionRequests.at(-1)).toEqual({
        evidence_id: 'ev-synthetic-1',
        signal: 'needs_example',
        incognito: false,
        persisted_to_memory: true,
      });

      // Next turn after consent enabled — widget resets for the new turn and records 'understood'
      await page.getByRole('textbox', { name: /your message/i }).fill('Recovery turn after consent enabled');
      await page.getByRole('textbox', { name: /your message/i }).press('Enter');
      await expect(page.getByText('Recovery turn succeeded cleanly after interruption.').first()).toBeVisible({
        timeout: 10_000,
      });
      const understoodBtn = page.getByRole('button', { name: /i understood it/i });
      await expect(understoodBtn).toBeVisible({ timeout: 5_000 });
      await expect(understoodBtn).toHaveAttribute('aria-pressed', 'false');
      await understoodBtn.click();
      await expect(understoodBtn).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByText(/learning feedback saved/i)).toBeVisible({ timeout: 5_000 });
      expect(comprehensionRequests.at(-1)).toEqual({
        evidence_id: 'ev-synthetic-1',
        signal: 'understood',
        incognito: false,
        persisted_to_memory: true,
      });

      // Toggle back off (Pause) and verify consent withdrawal recorded + comprehension feedback hides
      await memBadge.click();
      await expect(memModal).toBeVisible({ timeout: 5_000 });
      await memModal.getByTestId('toggle-memory-consent-button').click();
      await expect.poll(() => consentWrites.includes(false)).toBe(true);
      await expect(memBadge).toContainText(/memory paused/i);
      await memModal.getByRole('button', { name: 'Close' }).click();
      await expect(page.getByText(/was the first passage clear/i)).toHaveCount(0);

      console.log(
        `[seeker-acceptance] mobile=${isMobile} streams=${streamCount} aborted=${abortedStreams} consentWrites=${JSON.stringify(consentWrites)} comprehensionFeedbackPresent=${compFeedbackVisible} comprehensionRequests=${JSON.stringify(comprehensionRequests)}`,
      );

      // 6. Synthetic second user UI isolation check (real /auth sign-in in fresh context)
      const secondUser = await createSyntheticUser(seekerFixture.cfg, 'seeker-iso');
      const isolatedCtx = await browser.newContext();
      await isolatedCtx.addInitScript(() => {
        localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
        localStorage.setItem('askmukthiguru_tour_completed', '1');
        localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
        localStorage.setItem('askmukthiguru_onboarded', '1');
      });
      try {
        const isoPage = await isolatedCtx.newPage();
        await isoPage.route(/\/api\/capabilities/, async (route) => {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ voice: false, attachments: false }),
          });
        });
        await isoPage.route(/\/api\/memory\/consent/, async (route) => {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ consent: false, has_consent: false }),
          });
        });
        await isoPage.route(/\/api\/teachings\/tips/, async (route) => {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ tips: [], generated_at: new Date().toISOString(), expires_at: new Date().toISOString() }),
          });
        });
        await isoPage.route(/\/api\/profile/, async (route) => {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ preferred_language: 'en', codemix_preference: false, topics_of_interest: [] }),
          });
        });
        await signInViaAuthUI(isoPage, secondUser.email, secondUser.password);
        await expect(isoPage.getByText('Recovery turn succeeded cleanly after interruption.')).toHaveCount(0);
      } finally {
        await isolatedCtx.close();
        await deleteSyntheticUser(seekerFixture.cfg, secondUser.id);
      }
    } finally {
      await context.close();
    }
  });
});
