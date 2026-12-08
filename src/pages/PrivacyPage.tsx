import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Cookie, Sprout } from 'lucide-react';
import { usePageMeta } from '@/hooks/usePageMeta';
import { buildCanonical, getPrivacyEmail } from '@/lib/domain';
import { PublicShell } from '@/components/layout/PublicShell';
import { Button } from '@/components/ui/button';
import {
  COOKIE_CONSENT_CHANGED_EVENT,
  getConsent,
  isAnalyticsConsentGranted,
  isGlobalPrivacyControlEnabled,
  openCookieSettings,
  type CookieConsentChoice,
} from '@/lib/cookieConsent';

const PrivacyPage = () => {
  const { t, i18n } = useTranslation();
  usePageMeta({
    title: t('privacy.pageTitle'),
    description: t('privacy.pageDescription'),
    canonical: buildCanonical('/privacy'),
  });

  const PRIVACY_REVISION_DATE = '2026-12-08';
  const [consentChoice, setConsentChoice] = useState<CookieConsentChoice | null>(() => getConsent());
  const [analyticsGranted, setAnalyticsGranted] = useState<boolean>(() => isAnalyticsConsentGranted());
  const [gpcActive, setGpcActive] = useState<boolean>(() => isGlobalPrivacyControlEnabled());

  useEffect(() => {
    const sync = () => {
      setConsentChoice(getConsent());
      setAnalyticsGranted(isAnalyticsConsentGranted());
      setGpcActive(isGlobalPrivacyControlEnabled());
    };
    window.addEventListener(COOKIE_CONSENT_CHANGED_EVENT, sync);
    window.addEventListener('storage', sync);
    return () => {
      window.removeEventListener(COOKIE_CONSENT_CHANGED_EVENT, sync);
      window.removeEventListener('storage', sync);
    };
  }, []);

  const consentStatusLabel = gpcActive
    ? t(
        'privacy.cookiesStatusGpc',
        'Current setting: Optional analytics off (Global Privacy Control active in your browser).',
      )
    : analyticsGranted
      ? t('privacy.cookiesStatusAccepted', 'Current setting: Optional analytics accepted.')
      : consentChoice === 'rejected'
        ? t('privacy.cookiesStatusRejected', 'Current setting: Essential storage only (optional analytics rejected).')
        : t('privacy.cookiesStatusUnset', 'Current setting: Essential storage only (no optional analytics accepted yet).');

  return (
    <PublicShell>
      <article className="w-full">
        <header className="max-w-3xl mx-auto px-4 sm:px-6 pt-10 sm:pt-14 pb-6 sm:pb-8">
          <div className="flex items-center gap-2 text-sm text-ojas-ink dark:text-ojas mb-5">
            <Sprout className="w-4 h-4" aria-hidden="true" />
            <span>AskMukthiGuru</span>
          </div>
          <h1 className="text-3xl sm:text-4xl font-semibold tracking-tight text-foreground">{t('privacy.title')}</h1>
          <p className="text-sm text-muted-foreground mt-2">
            {t('privacy.lastUpdated', {
              date: new Date(PRIVACY_REVISION_DATE).toLocaleDateString(i18n.language),
            })}
          </p>
        </header>
        <section className="max-w-3xl mx-auto px-4 sm:px-6 pb-14">
          <div className="rounded-3xl border border-hairline bg-card/80 backdrop-blur-md px-5 py-7 sm:px-8 sm:py-9 shadow-sm">
            <div className="prose prose-sm sm:prose-base dark:prose-invert max-w-none">
              <p>{t('privacy.intro')}</p>
              <h2>{t('privacy.whatWeStore')}</h2>
              <ul>
                <li>{t('privacy.storeEmail')}</li>
                <li>{t('privacy.storeChats')}</li>
                <li>{t('privacy.storeMemory')}</li>
                <li>{t('privacy.storeMeditation')}</li>
              </ul>
              <h2>{t('privacy.cookiesTitle', 'Cookies, local storage & analytics')}</h2>
              <ul>
                <li>
                  {t(
                    'privacy.cookiesNecessary',
                    'Strictly necessary storage & security cookies: browser storage for your theme, language, safety notice, and local chat drafts, plus hosting security cookies (such as Cloudflare __cf_bm) that keep the site working and protected.',
                  )}
                </li>
                <li>
                  {t(
                    'privacy.cookiesOptional',
                    'Optional analytics & performance diagnostics: site interaction analytics (analytics_storage), Web Vitals, and Sentry error replays stay off by default and only activate if you choose Accept — unless your browser sends a Global Privacy Control (GPC) signal, which keeps optional analytics off.',
                  )}
                </li>
              </ul>
              <p>
                {t(
                  'privacy.cookiesWithdraw',
                  'You can review, accept, or withdraw optional analytics consent at any time using Cookie settings below, in the site footer, or under Profile → Settings.',
                )}
              </p>
              <div className="not-prose mt-3 mb-6 flex flex-wrap items-center gap-3 rounded-2xl border border-hairline bg-background/60 p-4">
                <p className="text-sm text-muted-foreground flex-1 min-w-[220px]" data-testid="privacy-cookie-status">
                  {consentStatusLabel}
                </p>
                <Button
                  type="button"
                  variant="outline"
                  className="gap-2 rounded-xl min-h-[44px]"
                  onClick={() => openCookieSettings()}
                >
                  <Cookie className="w-4 h-4" aria-hidden="true" />
                  {t('common.cookieSettings', 'Cookie settings')}
                </Button>
              </div>
              <h2>{t('privacy.whatWeNeverDo')}</h2>
              <ul>
                <li>{t('privacy.neverSell')}</li>
                <li>{t('privacy.neverTrain')}</li>
                <li>{t('privacy.neverAds')}</li>
              </ul>
              <h2>{t('privacy.yourRights')}</h2>
              <p>
                {t(
                  'privacy.selfServiceText',
                  'You can export or delete your data yourself at any time: sign in, open Profile → Settings, then use Export data or Delete Account.',
                )}{' '}
                <Link to="/profile?tab=settings">{t('privacy.exportLink', 'Export data')}</Link>
                {' · '}
                <Link to="/profile?tab=settings">{t('privacy.deleteLink', 'Delete Account')}</Link>
              </p>
              <p>
                {t('privacy.exportDeletion', 'For anything else, including a grievance under the DPDP Act, email')}
                <a href={`mailto:${getPrivacyEmail()}`}> {getPrivacyEmail()}</a>.
              </p>
              <h2>{t('privacy.launchTitle')}</h2>
              <p>
                {t('privacy.launchText')}{' '}
                <Link to="/unsubscribe">{t('launchUpdates.unsubscribeLink')}</Link>
              </p>
              <h2>{t('privacy.aiDisclosure')}</h2>
              <p>{t('privacy.aiDisclosureText')}</p>
              <p>
                {t('privacy.aiBoundariesNote')}
              </p>
              <p>
                {t(
                  'privacy.serviceAvailabilityNote',
                  'Service availability: if our backend, AI provider, or verification check is unavailable or unconfigured, the app reports that the service is unavailable instead of presenting an unverified reply as a sourced teaching. Guides and breathwork practices remain readable without a live backend.',
                )}
              </p>
            </div>
          </div>
          <Link to="/" className="inline-flex mt-6 text-sm text-ojas-ink dark:text-ojas hover:underline">
            {t('privacy.backToHome')}
          </Link>
        </section>
      </article>
    </PublicShell>
  );
};

export default PrivacyPage;
