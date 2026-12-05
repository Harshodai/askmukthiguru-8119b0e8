export const COOKIE_CONSENT_STORAGE_KEY = 'askmukthiguru_consent_v1';
export const COOKIE_CONSENT_CHANGED_EVENT = 'askmukthiguru:cookie_consent_changed';
export const OPEN_COOKIE_SETTINGS_EVENT = 'askmukthiguru:open_cookie_settings';

export type CookieConsentChoice = 'accepted' | 'rejected';
export type ConsentStorageValue = 'granted' | 'denied';

export interface ConsentModeSignals {
  analytics_storage: ConsentStorageValue;
  ad_storage: 'denied';
  ad_user_data: 'denied';
  ad_personalization: 'denied';
  functionality_storage: 'granted';
  security_storage: 'granted';
}

export interface CookieConsentState {
  choice: CookieConsentChoice | null;
  analytics_storage: ConsentStorageValue;
  globalPrivacyControl: boolean;
  updatedAt: string;
}

declare global {
  interface Navigator {
    globalPrivacyControl?: boolean;
  }

  interface Window {
    dataLayer?: unknown[];
    gtag?: (...args: unknown[]) => void;
    __askmukthiguruConsent?: Omit<CookieConsentState, 'updatedAt'> & { updatedAt?: string };
  }
}

export function isGlobalPrivacyControlEnabled(): boolean {
  return typeof navigator !== 'undefined' && navigator.globalPrivacyControl === true;
}

export function getConsent(): CookieConsentChoice | null {
  try {
    const raw = localStorage.getItem(COOKIE_CONSENT_STORAGE_KEY);
    return raw === 'accepted' || raw === 'rejected' ? raw : null;
  } catch {
    return null;
  }
}

export function isAnalyticsConsentGranted(): boolean {
  return getConsent() === 'accepted' && !isGlobalPrivacyControlEnabled();
}

export function buildConsentModeSignals(choice: CookieConsentChoice | null): ConsentModeSignals {
  const analyticsGranted = choice === 'accepted' && !isGlobalPrivacyControlEnabled();
  return {
    analytics_storage: analyticsGranted ? 'granted' : 'denied',
    ad_storage: 'denied',
    ad_user_data: 'denied',
    ad_personalization: 'denied',
    functionality_storage: 'granted',
    security_storage: 'granted',
  };
}

export function applyConsentSignals(choice: CookieConsentChoice | null = getConsent()): CookieConsentState {
  const gpc = isGlobalPrivacyControlEnabled();
  const payload = buildConsentModeSignals(choice);
  const state: CookieConsentState = {
    choice,
    analytics_storage: payload.analytics_storage,
    globalPrivacyControl: gpc,
    updatedAt: new Date().toISOString(),
  };

  if (typeof window !== 'undefined') {
    window.dataLayer = window.dataLayer || [];
    window.dataLayer.push(['consent', 'update', payload]);
    if (typeof window.gtag === 'function') {
      window.gtag('consent', 'update', payload);
    }
    window.__askmukthiguruConsent = state;
    window.dispatchEvent(new CustomEvent(COOKIE_CONSENT_CHANGED_EVENT, { detail: state }));
  }

  return state;
}

export function saveConsentChoice(choice: CookieConsentChoice): CookieConsentState {
  try {
    localStorage.setItem(COOKIE_CONSENT_STORAGE_KEY, choice);
  } catch {
    /* storage quota or private mode — still emit runtime consent signals */
  }
  return applyConsentSignals(choice);
}

export function openCookieSettings(): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(OPEN_COOKIE_SETTINGS_EVENT));
  }
}
