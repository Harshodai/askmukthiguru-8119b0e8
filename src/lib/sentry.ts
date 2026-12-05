import * as Sentry from "@sentry/react";
import { COOKIE_CONSENT_CHANGED_EVENT, isAnalyticsConsentGranted } from "./cookieConsent";

const DSN = import.meta.env.VITE_SENTRY_DSN as string | undefined;
const OPTIONAL_BREADCRUMB_CATEGORIES = new Set(["navigation", "web-vital", "ui.click", "ui.input"]);

let optionalIntegrationsAdded = false;

type SentryConsentWindow = Window & { __askmukthiguruSentryConsentListener?: EventListener };

function buildReplayIntegration() {
  return Sentry.replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    maskAllInputs: true,
  });
}

function syncSentryConsent() {
  const analyticsAllowed = isAnalyticsConsentGranted();
  if (typeof Sentry.getClient === "function") {
    const client = Sentry.getClient();
    const options = client?.getOptions?.() as
      | { tracesSampleRate?: number; replaysOnErrorSampleRate?: number }
      | undefined;
    if (options) {
      options.tracesSampleRate = analyticsAllowed ? 0.1 : 0;
      options.replaysOnErrorSampleRate = analyticsAllowed ? 0.5 : 0;
    }
  }
  if (analyticsAllowed && !optionalIntegrationsAdded && typeof Sentry.addIntegration === "function") {
    Sentry.addIntegration(Sentry.browserTracingIntegration());
    Sentry.addIntegration(buildReplayIntegration());
    optionalIntegrationsAdded = true;
  }
}

/** Sentry is enabled only when a DSN is configured AND this is a production
 *  build. No hostname gating: Railway-served SPAs and native WebViews
 *  (localhost inside Capacitor) must report too. */
export function sentryEnabled(): boolean {
  return Boolean(DSN && DSN.trim()) && Boolean(import.meta.env.PROD);
}

export function initSentry() {
  if (!sentryEnabled()) return;

  const analyticsAllowed = isAnalyticsConsentGranted();
  optionalIntegrationsAdded = analyticsAllowed;

  Sentry.init({
    dsn: DSN,
    environment: import.meta.env.MODE,
    // BrowserSession emits session envelopes that do not pass through
    // beforeSend. Keep it disabled so sessions are not reported before
    // optional analytics consent or after it is withdrawn.
    defaultIntegrations: Sentry.getDefaultIntegrations({}).filter(
      (integration) => integration.name !== "BrowserSession",
    ),
    // Avoid sending transport-level discarded-event summaries without consent.
    sendClientReports: false,
    tracesSampleRate: analyticsAllowed ? 0.1 : 0,
    replaysSessionSampleRate: 0,
    replaysOnErrorSampleRate: analyticsAllowed ? 0.5 : 0,
    // P1-FE-14: the error-replay DOM capture includes the chat UI, which holds
    // personal/spiritual questions. Mask all text, block media, and mask input
    // fields so replay frames never expose chat content. Replay & tracing stay
    // disabled unless analytics consent is granted (and GPC is not set).
    integrations: analyticsAllowed
      ? [Sentry.browserTracingIntegration(), buildReplayIntegration()]
      : [],
    beforeBreadcrumb(breadcrumb) {
      if (
        !isAnalyticsConsentGranted() &&
        breadcrumb.category &&
        OPTIONAL_BREADCRUMB_CATEGORIES.has(breadcrumb.category)
      ) {
        return null;
      }
      return breadcrumb;
    },
    beforeSendTransaction(event) {
      return isAnalyticsConsentGranted() ? event : null;
    },
    // Exception events can contain URLs, error messages, and feature context.
    // Recheck consent at send time so queued errors are also dropped after
    // analytics consent is withdrawn or GPC becomes active.
    beforeSend(event) {
      return isAnalyticsConsentGranted() ? event : null;
    },
    // Filter noisy/expected errors
    ignoreErrors: [
      "ResizeObserver loop limit exceeded",
      "ResizeObserver loop completed with undelivered notifications",
      "NetworkError when attempting to fetch resource",
      "Failed to fetch",
      "AbortError",
    ],
  });

  if (typeof window !== "undefined") {
    const win = window as SentryConsentWindow;
    if (win.__askmukthiguruSentryConsentListener) {
      window.removeEventListener(COOKIE_CONSENT_CHANGED_EVENT, win.__askmukthiguruSentryConsentListener);
    }
    const listener: EventListener = () => syncSentryConsent();
    win.__askmukthiguruSentryConsentListener = listener;
    window.addEventListener(COOKIE_CONSENT_CHANGED_EVENT, listener);
  }
}

/** Add a pageview breadcrumb for session timeline visibility when analytics consent is granted. */
export function trackPageview(path: string) {
  if (!sentryEnabled() || !isAnalyticsConsentGranted()) return;
  Sentry.addBreadcrumb({
    category: "navigation",
    message: path,
    level: "info",
  });
}

/** Tag an error with a feature area for actionable stack traces. */
export function captureFeatureError(
  err: unknown,
  feature: "chat" | "translation" | "language" | "meditation" | "auth",
  extra?: Record<string, unknown>,
) {
  if (!sentryEnabled()) {
    console.error(`[${feature}]`, err, extra);
    return;
  }
  // Avoid collecting or queueing personal/error context before optional
  // diagnostics consent. beforeSend is a second check at transport time.
  if (!isAnalyticsConsentGranted()) return;
  Sentry.withScope((scope) => {
    scope.setTag("feature", feature);
    if (extra) scope.setContext("extra", extra);
    Sentry.captureException(err);
  });
}
