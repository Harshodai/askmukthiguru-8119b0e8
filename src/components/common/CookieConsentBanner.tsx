import { useTranslation } from 'react-i18next';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Cookie, X } from 'lucide-react';
import { motion, AnimatePresence } from 'framer-motion';
import { Capacitor } from '@capacitor/core';
import { DISCLAIMER_ACCEPTED_EVENT, isDisclaimerAccepted } from './SafetyDisclaimer';
import { Switch } from '@/components/ui/switch';
import {
  COOKIE_CONSENT_STORAGE_KEY,
  OPEN_COOKIE_SETTINGS_EVENT,
  applyConsentSignals,
  getConsent,
  isGlobalPrivacyControlEnabled,
  saveConsentChoice,
  type CookieConsentChoice,
} from '@/lib/cookieConsent';

export { getConsent } from '@/lib/cookieConsent';

/**
 * DPDP (India) + GDPR friendly consent banner. Persists choice in localStorage,
 * emits Consent Mode v2 signals to window.dataLayer/gtag, respects browser GPC,
 * and reopens on demand via OPEN_COOKIE_SETTINGS_EVENT.
 */
export const CookieConsentBanner = () => {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);
  const [currentChoice, setCurrentChoice] = useState<CookieConsentChoice | null>(() => getConsent());
  const [gpcActive, setGpcActive] = useState<boolean>(() => isGlobalPrivacyControlEnabled());
  // Per-purpose settings panel (from main, 95254c682): a seeker can turn analytics on or off
  // directly instead of only Accept/Reject.
  const [settings, setSettings] = useState(false);
  const [analytics, setAnalytics] = useState(false);
  const bannerRef = useRef<HTMLDivElement | null>(null);

  // Sync runtime consent signals on mount, cross-tab storage updates, and explicit
  // "Cookie settings" reopen triggers from footer/privacy/profile controls.
  useEffect(() => {
    applyConsentSignals(getConsent());

    const handleStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== COOKIE_CONSENT_STORAGE_KEY) return;
      const next = getConsent();
      setCurrentChoice(next);
      setGpcActive(isGlobalPrivacyControlEnabled());
      applyConsentSignals(next);
      if (next !== null) setVisible(false);
    };

    const handleOpenSettings = () => {
      setCurrentChoice(getConsent());
      setGpcActive(isGlobalPrivacyControlEnabled());
      setVisible(true);
    };

    window.addEventListener('storage', handleStorage);
    window.addEventListener(OPEN_COOKIE_SETTINGS_EVENT, handleOpenSettings);
    return () => {
      window.removeEventListener('storage', handleStorage);
      window.removeEventListener(OPEN_COOKIE_SETTINGS_EVENT, handleOpenSettings);
    };
  }, []);

  // The banner is fixed to the bottom edge, so on a phone it sits on top of
  // whatever the page puts there (e.g. the "Forgot your password?" link on
  // /auth) and a seeker cannot scroll that control clear of it. While it is
  // showing, reserve its height as bottom padding on <body> so the page can
  // always scroll past it.
  useEffect(() => {
    if (!visible) return;
    const el = bannerRef.current;
    if (!el) return;
    const root = document.documentElement;
    const sync = () => root.style.setProperty('--cookie-banner-h', `${el.offsetHeight + 24}px`);
    sync();
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(sync) : null;
    observer?.observe(el);
    return () => {
      observer?.disconnect();
      root.style.removeProperty('--cookie-banner-h');
    };
  }, [visible]);

  // Wait for the safety notice. Showing both at once stacked three first-run
  // prompts on a new seeker (faculty review P2).
  useEffect(() => {
    if (getConsent() !== null) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const show = () => {
      timer = setTimeout(() => {
        if (getConsent() === null) {
          setCurrentChoice(null);
          setGpcActive(isGlobalPrivacyControlEnabled());
          setVisible(true);
        }
      }, 800);
    };
    if (isDisclaimerAccepted()) {
      show();
      return () => clearTimeout(timer);
    }
    window.addEventListener(DISCLAIMER_ACCEPTED_EVENT, show, { once: true });
    return () => {
      window.removeEventListener(DISCLAIMER_ACCEPTED_EVENT, show);
      clearTimeout(timer);
    };
  }, []);

  const decide = (choice: CookieConsentChoice) => {
    saveConsentChoice(choice);
    setCurrentChoice(choice);
    setGpcActive(isGlobalPrivacyControlEnabled());
    setVisible(false);
    setSettings(false);
  };

  const openSettings = () => {
    setAnalytics(currentChoice === 'accepted');
    setSettings(true);
  };

  // Settings stay reachable on admin routes too (main, 95254c682), so no route check here.
  if (Capacitor.isNativePlatform()) return null;

  return (
    <AnimatePresence>
      {visible && (
        <motion.div
          ref={bannerRef}
          initial={{ y: 100, opacity: 0 }}
          animate={{ y: 0, opacity: 1 }}
          exit={{ y: 100, opacity: 0 }}
          transition={{ duration: 0.25 }}
          role="dialog"
          aria-label={t('common.cookiesConsent', 'Cookie and storage choices')}
          className={`fixed bottom-[calc(0.5rem+env(safe-area-inset-bottom))] sm:bottom-[calc(1rem+env(safe-area-inset-bottom))] left-3 right-3 sm:left-auto sm:right-4 sm:max-w-sm md:max-w-md max-h-[96px] overflow-y-auto z-[60] rounded-xl border border-border/60 bg-card/95 backdrop-blur-md shadow-lg px-3 py-2 sm:p-4 sm:max-h-none`}
        >
          <div className="flex items-start gap-2.5">
            <div className="hidden sm:flex w-9 h-9 rounded-full bg-ojas/12 border border-ojas/25 items-center justify-center flex-shrink-0">
              <Cookie className="w-4 h-4 text-ojas" />
            </div>
            <div className="flex-1 space-y-1.5">
              <p className="sm:hidden text-xs text-muted-foreground leading-snug">
                {t('common.cookieNoticeShort', 'Optional analytics stay off unless you accept.')}{' '}
                <Link
                  to="/privacy"
                  className="text-foreground dark:text-cream font-semibold underline underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-sm"
                >
                  {t('common.privacy', 'Privacy')}
                </Link>
              </p>
              <p className="hidden sm:block text-sm text-muted-foreground leading-snug">
                <span className="font-medium text-foreground">
                  {t('common.cookieNoticeTitle', 'Cookie & storage choices')}.
                </span>{' '}
                {t(
                  'common.cookieNoticeBody',
                  'Strictly necessary storage and hosting security cookies keep the app working. Optional analytics stay off unless you choose Accept, and stay off under Global Privacy Control.',
                )}{' '}
                <Link
                  to="/privacy"
                  className="text-foreground dark:text-cream font-semibold underline underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-sm"
                >
                  {t('common.privacy', 'Privacy')}
                </Link>
                .
              </p>
              {gpcActive ? (
                <p className="hidden sm:block text-xs text-muted-foreground leading-snug">
                  {t(
                    'common.cookieGpcActive',
                    'Browser Global Privacy Control is active, so optional analytics stay off.',
                  )}
                </p>
              ) : currentChoice !== null ? (
                <p className="hidden sm:block text-xs text-muted-foreground leading-snug">
                  {currentChoice === 'accepted'
                    ? t('common.cookieCurrentAccepted', 'Current choice: Optional analytics accepted.')
                    : t('common.cookieCurrentRejected', 'Current choice: Strictly necessary storage only.')}
                </p>
              ) : null}
              {/* English literals as on main: these strings are not in en.json yet, because the
                  approved locale sync (npm run i18n:sync) calls a paid translation model. */}
              {settings && (
                <div className="space-y-3 text-sm">
                  <p>Necessary — always on</p>
                  <label className="flex items-center justify-between gap-3">
                    Analytics, provided by Lovable
                    <Switch
                      aria-label="Analytics, provided by Lovable"
                      checked={analytics && !gpcActive}
                      disabled={gpcActive}
                      onCheckedChange={setAnalytics}
                    />
                  </label>
                  <Button variant="outline" onClick={() => decide(analytics && !gpcActive ? 'accepted' : 'rejected')}>
                    Save choices
                  </Button>
                </div>
              )}
              <div className="flex gap-2 pt-0.5">
                <Button size="sm" variant="outline" className="min-h-[44px] flex-1 sm:flex-none text-sm px-4" onClick={() => decide('rejected')}>
                  {t('common.cookieRejectAll', 'Reject all')}
                </Button>
                <Button size="sm" className="min-h-[44px] flex-1 sm:flex-none text-sm px-4 bg-ojas hover:bg-ojas-dark !text-primary-foreground" onClick={() => decide('accepted')}>
                  {t('common.cookieAcceptAll', 'Accept all')}
                </Button>
                {!settings && (
                  <Button size="sm" variant="ghost" className="sm:hidden min-h-[44px] flex-1 text-sm px-2" onClick={openSettings}>
                    {t('common.cookieSettingsShort', 'Settings')}
                  </Button>
                )}
              </div>
              {!settings && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="hidden sm:inline-flex min-h-[44px]"
                  onClick={openSettings}
                >
                  {t('common.cookieSettings', 'Cookie settings')}
                </Button>
              )}
            </div>
            <button
              type="button"
              onClick={() => decide('rejected')}
              className="hidden sm:flex min-h-[44px] min-w-[44px] items-center justify-center rounded-lg hover:bg-muted text-muted-foreground"
              aria-label={t('common.dismiss') === 'common.dismiss' ? 'Dismiss' : t('common.dismiss')}
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

        </motion.div>
      )}
    </AnimatePresence>
  );
};
