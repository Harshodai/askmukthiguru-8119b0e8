import { useTranslation } from 'react-i18next';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Cookie, X } from 'lucide-react';
import { motion, AnimatePresence } from 'framer-motion';
import { Capacitor } from '@capacitor/core';
import { DISCLAIMER_ACCEPTED_EVENT, isDisclaimerAccepted } from './SafetyDisclaimer';
import { needsAnswer, onConsentChange, readChoice, saveChoices } from '@/lib/consent';
import { Switch } from '@/components/ui/switch';

const STORAGE_KEY = 'askmukthiguru_consent_v1';

type Consent = 'accepted' | 'rejected';

export const getConsent = (): Consent | null => {
  const choice = readChoice('analytics');
  return choice === 'granted' ? 'accepted' : choice === 'denied' ? 'rejected' : null;
};

/**
 * Existing nonblocking banner connected to per-purpose Consent Mode.
 */
export const CookieConsentBanner = () => {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);
  const [settings, setSettings] = useState(false);
  const [analytics, setAnalytics] = useState(false);
  const privacySignal = (navigator as Navigator & { globalPrivacyControl?: boolean }).globalPrivacyControl === true;
  const bannerRef = useRef<HTMLDivElement | null>(null);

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
    // The old notice did not explain analytics. Preserve refusals only;
    // acceptance of essential cookies is not analytics permission.
    try {
      if (readChoice('analytics') === null && localStorage.getItem(STORAGE_KEY) === 'rejected') {
        saveChoices({ analytics: 'denied' });
      }
    } catch { /* storage unavailable */ }
    let timer: ReturnType<typeof setTimeout> | undefined;
    let disposed = false;
    const show = () => {
      void needsAnswer(['analytics']).then((required) => {
        if (required && !disposed) timer = setTimeout(() => setVisible(true), 800);
      });
    };
    const unsubscribe = onConsentChange(() => setAnalytics(readChoice('analytics') === 'granted'));
    if (isDisclaimerAccepted()) {
      show();
      return () => { disposed = true; clearTimeout(timer); unsubscribe(); };
    }
    window.addEventListener(DISCLAIMER_ACCEPTED_EVENT, show, { once: true });
    return () => {
      window.removeEventListener(DISCLAIMER_ACCEPTED_EVENT, show);
      disposed = true;
      clearTimeout(timer);
      unsubscribe();
    };
  }, []);

  const decide = (choice: Consent) => {
    saveChoices({ analytics: choice === 'accepted' ? 'granted' : 'denied' });
    setVisible(false);
    setSettings(false);
  };


  if (Capacitor.isNativePlatform()) return null;

  return (
    <AnimatePresence mode="sync">
      {!visible && (
        <Button variant="ghost" size="sm" className="fixed bottom-1 left-2 z-[60] h-7 text-xs bg-background/90" onClick={() => {
          setAnalytics(readChoice('analytics') === 'granted');
          setSettings(true);
          setVisible(true);
        }}>Cookie settings</Button>
      )}
      {visible && (
        <motion.div
          ref={bannerRef}
          initial={{ y: 100, opacity: 0 }}
          animate={{ y: 0, opacity: 1 }}
          exit={{ y: 100, opacity: 0 }}
          transition={{ duration: 0.25 }}
          role="dialog"
          aria-label={t('common.cookiesConsent')}
          className={`fixed bottom-[calc(0.75rem+env(safe-area-inset-bottom))] sm:bottom-[calc(1rem+env(safe-area-inset-bottom))] left-3 right-3 sm:left-auto sm:right-4 sm:max-w-sm md:max-w-md z-[60] rounded-xl border border-border/60 bg-card/95 backdrop-blur-md shadow-lg p-3 sm:p-4`}
        >
          <div className="flex items-start gap-2.5">
            <div className="hidden sm:flex w-9 h-9 rounded-full bg-ojas/12 border border-ojas/25 items-center justify-center flex-shrink-0">
              <Cookie className="w-4 h-4 text-ojas" />
            </div>
            <div className="flex-1 space-y-1.5">
              <p className="text-sm text-muted-foreground leading-snug">
                We count visits without identifying you. If you accept, we also measure clicks. This helps us improve the site.{' '}
                <Link to="/privacy" className="text-foreground dark:text-cream font-semibold underline underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-sm">{t('common.privacy')}</Link>.
              </p>
              {settings && <div className="space-y-3 text-sm">
                <p>Necessary — always on</p>
                {privacySignal && <p>Your browser’s privacy signal applies.</p>}
                <label className="flex items-center justify-between gap-3">Analytics, provided by Lovable
                  <Switch aria-label="Analytics, provided by Lovable" checked={analytics && !privacySignal} disabled={privacySignal} onCheckedChange={setAnalytics} />
                </label>
                <Button variant="outline" onClick={() => decide(analytics && !privacySignal ? 'accepted' : 'rejected')}>Save choices</Button>
              </div>}
              <div className="flex gap-2 pt-0.5">
                <Button size="sm" variant="outline" className="min-h-[44px] flex-1 sm:flex-none text-sm px-4" onClick={() => decide('rejected')}>
                  Reject all
                </Button>
                <Button size="sm" variant="outline" className="min-h-[44px] flex-1 sm:flex-none text-sm px-4" onClick={() => decide('accepted')}>
                  Accept all
                </Button>
              </div>
              {!settings && <Button variant="ghost" size="sm" onClick={() => { setAnalytics(readChoice('analytics') === 'granted'); setSettings(true); }}>Cookie settings</Button>}
            </div>
            <button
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
