/**
 * Workstream B — Voice & Mobile Acceptance (Desktop Chromium + Mobile Chrome + Mobile Safari).
 *
 * Real local services:
 *   - Built Vite React bundle (127.0.0.1:4173) with service workers blocked
 *   - Local Supabase Auth + Postgres REST (127.0.0.1:54321) via real /auth UI sign-in
 *
 * Simulated browser/transport dependencies (no paid provider calls, no hardware mic/speaker):
 *   - navigator.mediaDevices.getUserMedia (NotAllowedError denial + controlled mock MediaRecorder)
 *   - window.speechSynthesis (deterministic playback start/cancel lifecycle)
 *   - /api/chat/stream, /api/capabilities, /api/memory/*, /api/profile, /api/teachings/tips, /api/speech/tts
 */
import { test as base, expect, type Page } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import {
  dismissCookieBanner,
  dismissSafetyDisclaimer,
  discoverLocalSupabaseConfig,
  type SupabaseConfig,
} from './support';

interface SyntheticUser {
  id: string;
  email: string;
  password: string;
}

const PASSWORD = process.env.E2E_TEST_PASSWORD ?? 'Password123!x'; // gitleaks:allow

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

const test = base.extend<{ voiceFixture: { cfg: SupabaseConfig; user: SyntheticUser } }>({
  voiceFixture: [
    async ({}, use) => {
      const cfg = discoverLocalSupabaseConfig();
      const user = await createSyntheticUser(cfg, 'voice-acc');
      await use({ cfg, user });
      await deleteSyntheticUser(cfg, user.id);
    },
    { scope: 'worker' },
  ],
});

test.use({ serviceWorkers: 'block' });

test.describe('Workstream B: Voice & Mobile Acceptance', () => {
  test('mic denial, playback cancel, text recovery, source navigation, keyboard/mobile layout, and stream interrupt', async ({
    context,
    voiceFixture,
    isMobile,
  }, testInfo) => {
    test.setTimeout(120_000);
    await context.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
      localStorage.setItem('askmukthiguru_onboarded', '1');

      // Remove native Web Speech so browser capability consistently exercises MediaRecorder + getUserMedia.
      try {
        delete (window as unknown as { SpeechRecognition?: unknown }).SpeechRecognition;
        delete (window as unknown as { webkitSpeechRecognition?: unknown }).webkitSpeechRecognition;
      } catch {
        // Ignore non-configurable property
      }

      class MockMediaRecorder {
        state = 'inactive';
        mimeType = 'audio/webm';
        ondataavailable: ((e: { data: Blob }) => void) | null = null;
        onstop: (() => void) | null = null;
        static isTypeSupported() {
          return true;
        }
        start() {
          this.state = 'recording';
        }
        stop() {
          this.state = 'inactive';
          this.onstop?.();
        }
      }
      Object.defineProperty(window, 'MediaRecorder', {
        configurable: true,
        writable: true,
        value: MockMediaRecorder,
      });
      Object.defineProperty(navigator, 'mediaDevices', {
        configurable: true,
        writable: true,
        value: {
          getUserMedia: () => Promise.reject(new DOMException('Permission denied', 'NotAllowedError')),
        },
      });

      // Deterministic speechSynthesis stub for playback + cancellation checks without audio hardware.
      (window as unknown as { __ttsSpeakCalls?: number; __ttsCancelCalls?: number }).__ttsSpeakCalls = 0;
      (window as unknown as { __ttsSpeakCalls?: number; __ttsCancelCalls?: number }).__ttsCancelCalls = 0;
      let activeUtterance: { onstart?: (() => void) | null; onerror?: ((e: { error: string }) => void) | null } | null = null;
      const stubSpeak = (utt: { onstart?: (() => void) | null; onend?: (() => void) | null; onerror?: ((e: { error: string }) => void) | null }) => {
        (window as unknown as { __ttsSpeakCalls: number }).__ttsSpeakCalls += 1;
        activeUtterance = utt;
        setTimeout(() => utt.onstart?.(), 10);
      };
      const stubCancel = () => {
        (window as unknown as { __ttsCancelCalls: number }).__ttsCancelCalls += 1;
        const u = activeUtterance;
        activeUtterance = null;
        u?.onerror?.({ error: 'canceled' });
      };
      const existingSynth = (window as unknown as { speechSynthesis?: Record<string, unknown> }).speechSynthesis;
      if (existingSynth) {
        const proto = Object.getPrototypeOf(existingSynth) as Record<string, unknown> | null;
        for (const target of [existingSynth, proto]) {
          if (!target) continue;
          try {
            Object.defineProperty(target, 'speak', { configurable: true, writable: true, value: stubSpeak });
            Object.defineProperty(target, 'cancel', { configurable: true, writable: true, value: stubCancel });
            Object.defineProperty(target, 'getVoices', {
              configurable: true,
              writable: true,
              value: () => [],
            });
          } catch {
            // Try next target
          }
        }
      } else {
        Object.defineProperty(window, 'speechSynthesis', {
          configurable: true,
          writable: true,
          value: {
            getVoices: () => [],
            addEventListener: () => {},
            removeEventListener: () => {},
            speak: stubSpeak,
            cancel: stubCancel,
            pause: () => {},
            resume: () => {},
            speaking: false,
            paused: false,
            pending: false,
          },
        });
      }
      if (typeof (window as unknown as { SpeechSynthesisUtterance?: unknown }).SpeechSynthesisUtterance === 'undefined') {
        (window as unknown as { SpeechSynthesisUtterance?: unknown }).SpeechSynthesisUtterance = class {
          text: string;
          lang = 'en-IN';
          rate = 1;
          pitch = 1;
          volume = 1;
          voice: unknown = null;
          onstart: (() => void) | null = null;
          onend: (() => void) | null = null;
          onerror: ((e: { error: string }) => void) | null = null;
          onpause: (() => void) | null = null;
          onresume: (() => void) | null = null;
          onboundary: ((e: { charIndex: number }) => void) | null = null;
          constructor(text: string) {
            this.text = text;
          }
        };
      }
    });

    const page = await context.newPage();
    let abortedStreams = 0;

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
              voice_input: 'available',
              whatsapp: 'disabled_by_policy',
            },
          },
        }),
      });
    });

    await page.route(/\/api\/memory\/consent/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ granted: false, has_consent: false }),
      });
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

    // Force the documented native-speech fallback so the cancellation check
    // observes a started utterance rather than stopping while `/tts` is still
    // awaiting a response.
    await page.route(/\/api\/speech\/tts(?:\?.*)?$/, async (route) => {
      await route.fulfill({ status: 503, contentType: 'application/json', body: '{"detail":"synthetic fallback"}' });
    });

    await page.route(/\/api\/chat\/stream/, async (route) => {
      const payload = route.request().postDataJSON() as { user_message?: string };
      const msg = payload?.user_message ?? '';

      if (msg.includes('Interrupt')) {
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

      const citation = {
        index: 1,
        evidence_id: 'ev-voice-1',
        source_span_id: 'ev-voice-1',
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

      const answerText = msg.includes('Recovery')
        ? 'Recovery turn succeeded cleanly after connection interruption.'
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
          citations: [citation],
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
      await signInViaAuthUI(page, voiceFixture.user.email, voiceFixture.user.password);

      // 1. Microphone permission denial + error surfacing + recovery to text
      const micBtn = page.getByTestId('start-voice-input-button');
      await expect(micBtn).toBeVisible({ timeout: 5_000 });
      await micBtn.click();

      await expect(page.getByText(/Microphone permission denied or microphone not found\./i).first()).toBeVisible({
        timeout: 5_000,
      });
      await expect(micBtn).toHaveAttribute('aria-pressed', 'false');

      const dismissErr = page.getByRole('button', { name: /dismiss error/i });
      if (await dismissErr.isVisible().catch(() => false)) {
        await dismissErr.click();
      }

      const composer = page.getByRole('textbox', { name: /your message/i });
      await composer.fill('How does observation dissolve suffering?');
      await composer.press('Enter');

      const teachingCard = page.getByTestId('guru-teaching-card').first();
      await expect(teachingCard).toBeVisible({ timeout: 10_000 });

      // 2. Playback cancellation via Read aloud -> Stop reading
      const readAloudBtn = page.getByRole('button', { name: /read aloud/i }).last();
      await expect(readAloudBtn).toBeVisible({ timeout: 5_000 });
      await readAloudBtn.click();
      await page.waitForFunction(
        () => ((window as unknown as { __ttsSpeakCalls?: number }).__ttsSpeakCalls ?? 0) > 0,
        undefined,
        { timeout: 5_000 },
      );
      const stopReadingBtn = page.getByRole('button', { name: /stop reading/i }).first();
      await expect(stopReadingBtn).toBeVisible({ timeout: 5_000 });
      await stopReadingBtn.click();
      await expect(stopReadingBtn).toBeHidden({ timeout: 5_000 });
      const ttsStats = await page.evaluate(() => ({
        speakCalls: (window as unknown as { __ttsSpeakCalls?: number }).__ttsSpeakCalls ?? 0,
        cancelCalls: (window as unknown as { __ttsCancelCalls?: number }).__ttsCancelCalls ?? 0,
      }));
      expect(ttsStats.speakCalls).toBeGreaterThanOrEqual(1);
      expect(ttsStats.cancelCalls).toBeGreaterThanOrEqual(1);

      // 3. Open the dedicated voice conversation mode from the composer. The
      // More actions menu only exposes attachments and voice-output settings.
      await page.getByTestId('open-voice-mode-button').click();
      const voiceModal = page.getByTestId('voice-mode-modal');
      await expect(voiceModal).toBeVisible({ timeout: 5_000 });
      await expect(voiceModal.getByText(/Microphone access denied/i).first()).toBeVisible({ timeout: 5_000 });
      await voiceModal.getByTestId('voice-mode-close-button').click();
      await expect(voiceModal).toBeHidden({ timeout: 5_000 });

      // 4. Source navigation: open Sources sheet, inspect item, jump to answer #1
      const sourcesBtn = page.getByTestId('header-sources-button');
      await expect(sourcesBtn).toBeVisible({ timeout: 5_000 });
      await sourcesBtn.click();
      const sourcesDialog = page.getByRole('dialog');
      await expect(sourcesDialog).toContainText('Synthetic Stillness Discourse');
      await sourcesDialog.getByRole('button', { name: /scroll to answer/i }).first().click();
      await expect(sourcesDialog).toBeHidden({ timeout: 5_000 });

      // Keyboard open + Escape close on clip modal
      const clipBtn = teachingCard.getByRole('button', { name: /Play clip: Sri Preethaji at 1:04/i });
      await clipBtn.focus();
      await page.keyboard.press('Enter');
      const clipModal = page.getByRole('dialog');
      await expect(clipModal).toBeVisible({ timeout: 5_000 });
      const closeClipBtn = clipModal.getByRole('button', { name: 'Close' });
      await closeClipBtn.focus();
      await page.keyboard.press('Enter');
      await expect(clipModal).toBeHidden({ timeout: 5_000 });

      // 5. Interrupted connection & recovery on next turn
      const activeComposer = page.getByRole('textbox', { name: /your message/i });
      await activeComposer.fill('Interrupt this streaming connection');
      await activeComposer.press('Enter');
      const stopGen = page.getByRole('button', { name: /stop generating/i }).last();
      await expect(stopGen).toBeVisible({ timeout: 5_000 });
      await stopGen.click();
      await expect(stopGen).toBeHidden({ timeout: 5_000 });
      expect(abortedStreams).toBeGreaterThanOrEqual(1);

      await activeComposer.fill('Recovery check after interrupted connection');
      await activeComposer.press('Enter');
      await expect(page.getByText('Recovery turn succeeded cleanly after connection interruption.')).toBeVisible({
        timeout: 10_000,
      });

      // 6. Viewport, touch-target, and soft-keyboard resize checks
      const overflowPx = await page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
      );
      expect(overflowPx).toBeLessThanOrEqual(1);

      if (isMobile) {
        const micBox = await micBtn.boundingBox();
        const srcBox = await sourcesBtn.boundingBox();
        expect(micBox?.height ?? 0).toBeGreaterThanOrEqual(44);
        expect(srcBox?.height ?? 0).toBeGreaterThanOrEqual(44);

        const origSize = page.viewportSize();
        if (origSize) {
          await page.setViewportSize({ width: origSize.width, height: 420 });
          const composerBox = await activeComposer.boundingBox();
          expect(composerBox).not.toBeNull();
          expect((composerBox?.y ?? 999) + (composerBox?.height ?? 0)).toBeLessThanOrEqual(420);
          await page.setViewportSize(origSize);
        }
      }

      console.log(
        `[voice-mobile-acceptance] project=${testInfo.project.name} mobile=${isMobile} speakCalls=${ttsStats.speakCalls} cancelCalls=${ttsStats.cancelCalls} abortedStreams=${abortedStreams} overflowPx=${overflowPx}`,
      );
    } finally {
      await context.close();
    }
  });

  test('capability unavailable hides mic input and Hindi locale renders translated voice & consent controls', async ({
    context,
    voiceFixture,
  }) => {
    test.setTimeout(90_000);
    await context.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
      localStorage.setItem('askmukthiguru_onboarded', '1');
      localStorage.setItem('i18nextLng', 'hi');
    });

    const page = await context.newPage();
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
              voice_input: 'unavailable',
              whatsapp: 'disabled_by_policy',
            },
          },
        }),
      });
    });
    await page.route(/\/api\/memory\/consent/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ granted: false, has_consent: false }),
      });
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
        body: JSON.stringify({ preferred_language: 'hi', codemix_preference: false, topics_of_interest: [] }),
      });
    });

    try {
      await signInViaAuthUI(page, voiceFixture.user.email, voiceFixture.user.password);
      // When voice_input capability is unavailable, composer mic button must not appear.
      await expect(page.getByTestId('start-voice-input-button')).toHaveCount(0);

      // Verify Hindi consent badge & modal render translated Hindi copy.
      const memBadge = page.getByTestId('personalization-badge');
      await expect(memBadge).toBeVisible({ timeout: 5_000 });
      await memBadge.click();
      const memModal = page.getByTestId('memory-settings-modal');
      await expect(memModal).toBeVisible({ timeout: 5_000 });
      await expect(memModal).not.toContainText('Spiritual Memory Settings');
      await memModal.getByRole('button', { name: /close|बंद/i }).click();
    } finally {
      await context.close();
    }
  });

  test('direct clip modal mounts WebVTT captions track and recovers across background/foreground visibility', async ({
    context,
    voiceFixture,
  }) => {
    test.setTimeout(90_000);
    await context.addInitScript(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      localStorage.setItem('askmukthiguru_tour_completed', '1');
      localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
      localStorage.setItem('askmukthiguru_onboarded', '1');
    });

    const page = await context.newPage();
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
              voice_input: 'available',
              whatsapp: 'disabled_by_policy',
            },
          },
        }),
      });
    });
    await page.route(/\/api\/memory\/consent/, async (route) => {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ granted: false, has_consent: false }) });
    });
    await page.route(/\/api\/memory(\?|$)/, async (route) => {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ memories: [], total: 0 }) });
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
    await page.route(/\/api\/media\/videos\//, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'video/mp4',
        body: Buffer.from('\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom'),
      });
    });
    await page.route(/\/api\/chat\/stream/, async (route) => {
      const citation = {
        index: 1,
        evidence_id: 'ev-direct-1',
        source_span_id: 'ev-direct-1',
        source: 'Direct Video Discourse',
        title: 'Direct Video Discourse',
        speaker: 'Sri Krishnaji',
        speaker_verified: true,
        url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
        playback_url: '/api/media/videos/synthetic-clip.mp4',
        timestamp_seconds: 12,
        playback_start_seconds: 12,
        playback_end_seconds: 22,
        quote: 'Awareness is the quiet ground beneath every thought.',
        text_snippet: 'Awareness is the quiet ground beneath every thought.',
        caption_status: 'reviewed',
      };
      const sse = [
        'event: status\ndata: Retrieving verified teachings\n\n',
        `event: message\ndata: ${JSON.stringify({ content: citation.quote })}\n\n`,
        `event: done\ndata: ${JSON.stringify({
          intent: 'QUERY',
          route_decision: 'first_person_bridge',
          grounding_state: 'grounded',
          citations_verified: true,
          verification: { passed: true, method: 'canonical_evidence', citations_verified: true, direct: true },
          citations: [citation],
        })}\n\n`,
        'data: [DONE]\n\n',
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    try {
      await signInViaAuthUI(page, voiceFixture.user.email, voiceFixture.user.password);
      const composer = page.getByRole('textbox', { name: /your message/i });
      await composer.fill('What is awareness?');
      await composer.press('Enter');

      const teachingCard = page.getByTestId('guru-teaching-card').first();
      await expect(teachingCard).toBeVisible({ timeout: 10_000 });
      await teachingCard.getByRole('button', { name: /Play clip: Sri Krishnaji/i }).click();

      const directPlayer = page.getByTestId('direct-video-player');
      await expect(directPlayer).toBeVisible({ timeout: 5_000 });
      const trackInfo = await directPlayer.evaluate(async (videoEl) => {
        const track = videoEl.querySelector('track[kind="captions"]') as HTMLTrackElement | null;
        if (!track?.src) return null;
        const text = await (await fetch(track.src)).text();
        return { kind: track.kind, label: track.label, text };
      });
      expect(trackInfo).not.toBeNull();
      expect(trackInfo?.text).toContain('WEBVTT');
      expect(trackInfo?.text).toContain('00:00:12.000 --> 00:00:22.000');
      expect(trackInfo?.text).toContain('Awareness is the quiet ground beneath every thought.');

      // Simulate mobile app background -> foreground transition and verify composer remains responsive.
      await page.evaluate(() => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
        document.dispatchEvent(new Event('visibilitychange'));
      });
      await page.evaluate(() => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
        document.dispatchEvent(new Event('visibilitychange'));
      });
      await page.getByRole('dialog').getByRole('button', { name: 'Close' }).click();
      await composer.fill('Still responsive after foreground return');
      await expect(composer).toHaveValue('Still responsive after foreground return');
    } finally {
      await context.close();
    }
  });
});
