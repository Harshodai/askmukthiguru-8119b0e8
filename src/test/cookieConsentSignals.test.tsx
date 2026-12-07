import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { mockSentry, mockWebVitals } = vi.hoisted(() => ({
  mockSentry: {
    init: vi.fn(),
    addBreadcrumb: vi.fn(),
    captureMessage: vi.fn(),
    captureException: vi.fn(),
    withScope: vi.fn((cb: (scope: unknown) => void) => cb({ setTag: vi.fn(), setContext: vi.fn() })),
    browserTracingIntegration: vi.fn(() => ({ name: 'browserTracing' })),
    replayIntegration: vi.fn(() => ({ name: 'replay' })),
    getDefaultIntegrations: vi.fn(() => [
      { name: 'BrowserSession' },
      { name: 'GlobalHandlers' },
    ]),
    getClient: vi.fn(),
    addIntegration: vi.fn(),
  },
  mockWebVitals: {
    onLCP: vi.fn(),
    onINP: vi.fn(),
    onCLS: vi.fn(),
    onFCP: vi.fn(),
    onTTFB: vi.fn(),
  },
}));

vi.mock('@sentry/react', () => ({ ...mockSentry }));
vi.mock('web-vitals', () => ({ ...mockWebVitals }));

import { CookieConsentBanner } from '@/components/common/CookieConsentBanner';
import { Footer } from '@/components/landing/Footer';
import { AccountDataCard } from '@/components/profile/settings/AccountDataCard';
import {
  COOKIE_CONSENT_CHANGED_EVENT,
  COOKIE_CONSENT_STORAGE_KEY,
  OPEN_COOKIE_SETTINGS_EVENT,
  applyConsentSignals,
  getConsent,
  isAnalyticsConsentGranted,
  openCookieSettings,
  saveConsentChoice,
} from '@/lib/cookieConsent';
import PrivacyPage from '@/pages/PrivacyPage';
import TrustPage from '@/pages/TrustPage';

const THEME_INIT_PATH = join(__dirname, '..', '..', 'public', 'theme-init.js');
const THEME_INIT_CODE = readFileSync(THEME_INIT_PATH, 'utf8');

function setGlobalPrivacyControl(value: boolean | undefined) {
  Object.defineProperty(window.navigator, 'globalPrivacyControl', {
    configurable: true,
    value,
  });
}

function l5eScanAnalyticsStorage(dataLayer: unknown[]): 'granted' | 'denied' | null {
  let result: 'granted' | 'denied' | null = null;
  for (const entry of dataLayer) {
    if (
      Array.isArray(entry) &&
      entry[0] === 'consent' &&
      (entry[1] === 'default' || entry[1] === 'update') &&
      entry[2] &&
      typeof entry[2] === 'object' &&
      'analytics_storage' in entry[2]
    ) {
      const val = (entry[2] as { analytics_storage?: unknown }).analytics_storage;
      if (val === 'granted' || val === 'denied') result = val;
    }
  }
  return result;
}

describe('public/theme-init.js synchronous Consent Mode v2 default', () => {
  beforeEach(() => {
    localStorage.clear();
    delete window.dataLayer;
    delete window.__askmukthiguruConsent;
    setGlobalPrivacyControl(undefined);
  });

  afterEach(() => {
    setGlobalPrivacyControl(undefined);
    cleanup();
  });

  it('pushes analytics_storage: denied default before any user decision', () => {
    new Function(THEME_INIT_CODE)();
    expect(Array.isArray(window.dataLayer)).toBe(true);
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('denied');
    expect(window.dataLayer?.[0]).toEqual([
      'consent',
      'default',
      expect.objectContaining({
        analytics_storage: 'denied',
        ad_storage: 'denied',
        ad_user_data: 'denied',
        ad_personalization: 'denied',
        functionality_storage: 'granted',
        security_storage: 'granted',
      }),
    ]);
  });

  it('grants analytics_storage default only when accepted and GPC is not enabled', () => {
    localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, 'accepted');
    new Function(THEME_INIT_CODE)();
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('granted');
  });

  it('forces analytics_storage: denied when navigator.globalPrivacyControl is true even if accepted', () => {
    localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, 'accepted');
    setGlobalPrivacyControl(true);
    new Function(THEME_INIT_CODE)();
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('denied');
  });
});

describe('cookieConsent helper signals and GPC enforcement', () => {
  beforeEach(() => {
    localStorage.clear();
    delete window.dataLayer;
    delete window.gtag;
    delete window.__askmukthiguruConsent;
    setGlobalPrivacyControl(undefined);
  });

  afterEach(() => {
    setGlobalPrivacyControl(undefined);
  });

  it('pushes dataLayer update, invokes gtag when present, sets __askmukthiguruConsent, and emits event', () => {
    const gtagSpy = vi.fn();
    window.gtag = gtagSpy;
    const changedSpy = vi.fn();
    window.addEventListener(COOKIE_CONSENT_CHANGED_EVENT, changedSpy);

    const acceptedState = saveConsentChoice('accepted');
    expect(acceptedState.analytics_storage).toBe('granted');
    expect(getConsent()).toBe('accepted');
    expect(isAnalyticsConsentGranted()).toBe(true);
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('granted');
    expect(gtagSpy).toHaveBeenCalledWith(
      'consent',
      'update',
      expect.objectContaining({ analytics_storage: 'granted', ad_storage: 'denied' }),
    );
    expect(window.__askmukthiguruConsent?.analytics_storage).toBe('granted');
    expect(changedSpy).toHaveBeenCalledTimes(1);

    const rejectedState = saveConsentChoice('rejected');
    expect(rejectedState.analytics_storage).toBe('denied');
    expect(isAnalyticsConsentGranted()).toBe(false);
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('denied');

    window.removeEventListener(COOKIE_CONSENT_CHANGED_EVENT, changedSpy);
  });

  it('respects navigator.globalPrivacyControl === true as denied even after accept', () => {
    setGlobalPrivacyControl(true);
    const state = saveConsentChoice('accepted');
    expect(state.analytics_storage).toBe('denied');
    expect(isAnalyticsConsentGranted()).toBe(false);
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('denied');
  });
});

describe('CookieConsentBanner truthful copy, storage sync, and reopen controls', () => {
  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
    delete window.dataLayer;
    delete window.__askmukthiguruConsent;
    setGlobalPrivacyControl(undefined);
  });

  afterEach(() => {
    setGlobalPrivacyControl(undefined);
    cleanup();
  });

  it('uses truthful wording and never claims "No third-party trackers"', async () => {
    render(
      <MemoryRouter>
        <CookieConsentBanner />
      </MemoryRouter>,
    );

    const accept = await screen.findByRole('button', { name: 'Accept all' }, { timeout: 2000 });
    expect(accept).toBeInTheDocument();
    expect(screen.queryByText(/no third-party trackers/i)).toBeNull();
    expect(screen.getByText(/strictly necessary storage and hosting security cookies/i)).toBeInTheDocument();
  });

  it('reopens via openCookieSettings(), reacts to Dismiss (X), and syncs cross-tab storage events', async () => {
    localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, 'accepted');
    render(
      <MemoryRouter>
        <CookieConsentBanner />
      </MemoryRouter>,
    );

    expect(screen.queryByRole('button', { name: 'Accept all' })).toBeNull();
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('granted');

    act(() => {
      openCookieSettings();
    });
    expect(await screen.findByRole('button', { name: 'Accept all' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(getConsent()).toBe('rejected');
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('denied');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Accept all' })).toBeNull());

    act(() => {
      openCookieSettings();
    });
    expect(await screen.findByRole('button', { name: 'Accept all' })).toBeInTheDocument();

    // Cross-tab update closes banner and updates dataLayer signals.
    act(() => {
      localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, 'accepted');
      window.dispatchEvent(new StorageEvent('storage', { key: COOKIE_CONSENT_STORAGE_KEY, newValue: 'accepted' }));
    });
    expect(l5eScanAnalyticsStorage(window.dataLayer ?? [])).toBe('granted');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Accept all' })).toBeNull());
  });

  it('exposes Cookie settings buttons in Footer, PrivacyPage, TrustPage, and AccountDataCard', async () => {
    localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, 'rejected');

    const { unmount } = render(
      <MemoryRouter>
        <Footer />
        <CookieConsentBanner />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: /cookie settings/i }));
    expect(await screen.findByRole('button', { name: 'Accept all' })).toBeInTheDocument();
    unmount();

    const openSpy = vi.fn();
    window.addEventListener(OPEN_COOKIE_SETTINGS_EVENT, openSpy);

    const privacyView = render(
      <MemoryRouter>
        <PrivacyPage />
      </MemoryRouter>,
    );
    expect(screen.getByText(/Cloudflare __cf_bm/i)).toBeInTheDocument();
    expect(screen.getAllByText(/Global Privacy Control/i).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/Service availability:/i)).toBeInTheDocument();
    const privacyCookieBtns = screen.getAllByRole('button', { name: /cookie settings/i });
    expect(privacyCookieBtns).toHaveLength(2); // PrivacyPage control + PublicShell Footer control
    fireEvent.click(privacyCookieBtns[0]);
    privacyView.unmount();

    const trustView = render(
      <MemoryRouter>
        <TrustPage />
      </MemoryRouter>,
    );
    expect(screen.getByText(/Recorded excerpts vs\. assistant guidance/i)).toBeInTheDocument();
    expect(screen.getByText(/When the service is unavailable/i)).toBeInTheDocument();
    expect(screen.getByText(/not an official channel and not endorsed/i)).toBeInTheDocument();
    const trustCookieBtns = screen.getAllByRole('button', { name: /cookie settings/i });
    expect(trustCookieBtns).toHaveLength(2); // TrustPage control + PublicShell Footer control
    fireEvent.click(trustCookieBtns[0]);
    trustView.unmount();

    const accountView = render(
      <MemoryRouter>
        <AccountDataCard />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: /cookie settings/i }));
    accountView.unmount();

    expect(openSpy).toHaveBeenCalledTimes(3);
    window.removeEventListener(OPEN_COOKIE_SETTINGS_EVENT, openSpy);
  });
});

describe('webVitals and Sentry consent gating', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.resetModules();
    vi.unstubAllEnvs();
    localStorage.clear();
    setGlobalPrivacyControl(undefined);
  });

  afterEach(() => {
    vi.resetModules();
    vi.unstubAllEnvs();
    setGlobalPrivacyControl(undefined);
  });

  it('gates Web Vitals until consent is granted and stops reporting once revoked', async () => {
    vi.stubEnv('VITE_SENTRY_DSN', 'https://abc@sentry.io/123');
    vi.stubEnv('PROD', true);

    const { initWebVitals } = await import('@/lib/webVitals');
    const consentMod = await import('@/lib/cookieConsent');
    initWebVitals();
    expect(mockWebVitals.onLCP).not.toHaveBeenCalled();

    // Grant consent -> initializes once.
    consentMod.saveConsentChoice('accepted');
    expect(mockWebVitals.onLCP).toHaveBeenCalledTimes(1);
    expect(mockWebVitals.onINP).toHaveBeenCalledTimes(1);

    const reportFn = mockWebVitals.onLCP.mock.calls[0][0] as (m: { name: string; value: number; id: string }) => void;
    reportFn({ name: 'LCP', value: 5000, id: 'lcp-1' });
    expect(mockSentry.addBreadcrumb).toHaveBeenCalledTimes(1);
    expect(mockSentry.captureMessage).toHaveBeenCalledTimes(1);

    // Revoke consent -> subsequent metric emissions stop immediately.
    consentMod.saveConsentChoice('rejected');
    reportFn({ name: 'LCP', value: 6000, id: 'lcp-2' });
    expect(mockSentry.addBreadcrumb).toHaveBeenCalledTimes(1);
    expect(mockSentry.captureMessage).toHaveBeenCalledTimes(1);
  });

  it('keeps Sentry replay and navigation breadcrumbs disabled without consent and enabled with consent', async () => {
    vi.stubEnv('VITE_SENTRY_DSN', 'https://abc@sentry.io/123');
    vi.stubEnv('PROD', true);

    const sentryDenied = await import('@/lib/sentry');
    sentryDenied.initSentry();
    expect(mockSentry.init).toHaveBeenCalledWith(
      expect.objectContaining({
        defaultIntegrations: [{ name: 'GlobalHandlers' }],
        sendClientReports: false,
        replaysOnErrorSampleRate: 0,
        tracesSampleRate: 0,
        integrations: [],
      }),
    );
    const config = mockSentry.init.mock.calls[0][0] as {
      beforeBreadcrumb: (b: { category?: string }) => unknown;
      beforeSend: (event: { message?: string }) => unknown;
    };
    expect(config.beforeBreadcrumb({ category: 'navigation' })).toBeNull();
    expect(config.beforeBreadcrumb({ category: 'web-vital' })).toBeNull();
    expect(config.beforeSend({ message: 'private error' })).toBeNull();
    sentryDenied.trackPageview('/chat');
    expect(mockSentry.addBreadcrumb).not.toHaveBeenCalled();

    vi.clearAllMocks();
    vi.resetModules();
    applyConsentSignals('accepted');
    localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, 'accepted');

    const sentryAllowed = await import('@/lib/sentry');
    sentryAllowed.initSentry();
    expect(mockSentry.init).toHaveBeenCalledWith(
      expect.objectContaining({
        defaultIntegrations: [{ name: 'GlobalHandlers' }],
        sendClientReports: false,
        replaysOnErrorSampleRate: 0.5,
        tracesSampleRate: 0.1,
      }),
    );
    expect(mockSentry.replayIntegration).toHaveBeenCalledTimes(1);
    const allowedConfig = mockSentry.init.mock.calls[0][0] as {
      beforeSend: (event: { message?: string }) => unknown;
    };
    const event = { message: 'reported error' };
    expect(allowedConfig.beforeSend(event)).toBe(event);
    sentryAllowed.trackPageview('/chat');
    expect(mockSentry.addBreadcrumb).toHaveBeenCalledWith(
      expect.objectContaining({ category: 'navigation', message: '/chat' }),
    );

    // Recheck occurs at send time, so an error queued before withdrawal cannot
    // leave after the user's choice changes.
    saveConsentChoice('rejected');
    expect(allowedConfig.beforeSend(event)).toBeNull();
  });

  it('keeps Sentry error events disabled while Global Privacy Control is active', async () => {
    vi.stubEnv('VITE_SENTRY_DSN', 'https://abc@sentry.io/123');
    vi.stubEnv('PROD', true);
    localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, 'accepted');
    setGlobalPrivacyControl(true);

    const sentry = await import('@/lib/sentry');
    sentry.initSentry();
    const config = mockSentry.init.mock.calls[0][0] as {
      beforeSend: (event: { message?: string }) => unknown;
    };
    expect(config.beforeSend({ message: 'private error' })).toBeNull();
    sentry.captureFeatureError(new Error('private error'), 'chat');
    expect(mockSentry.captureException).not.toHaveBeenCalled();
  });
});
