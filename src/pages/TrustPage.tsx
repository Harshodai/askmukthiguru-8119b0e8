import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Cookie, Sprout } from 'lucide-react';
import { usePageMeta } from '@/hooks/usePageMeta';
import { buildCanonical, getPrivacyEmail } from '@/lib/domain';
import { PublicShell } from '@/components/layout/PublicShell';
import { Button } from '@/components/ui/button';
import { openCookieSettings } from '@/lib/cookieConsent';

/**
 * Public trust page — factual description of current product behaviour only.
 * Every claim here maps to code: grounding states (app/grounding.py),
 * citations (components/chat/CitationCard.tsx), anti-fabrication filtering
 * (services/okf_quality_filter.py), input guardrails (pipeline builder order)
 * and the crisis helpline registry (config/helplines.yaml). No metrics.
 */
const TrustPage = () => {
  const { t, i18n } = useTranslation();
  usePageMeta({
    title: t('trust.pageTitle'),
    description: t('trust.pageDescription'),
    canonical: buildCanonical('/trust'),
  });

  const TRUST_REVISION_DATE = '2026-12-05';

  return (
    <PublicShell>
      <article className="w-full">
        <header className="max-w-3xl mx-auto px-4 sm:px-6 pt-10 sm:pt-14 pb-6 sm:pb-8">
          <div className="flex items-center gap-2 text-sm text-ojas-ink dark:text-ojas mb-5">
            <Sprout className="w-4 h-4" aria-hidden="true" />
            <span>AskMukthiGuru</span>
          </div>
          <h1 className="text-3xl sm:text-4xl font-semibold tracking-tight text-foreground">
            {t('trust.title')}
          </h1>
          <p className="text-sm text-muted-foreground mt-2">
            {t('trust.lastUpdated', {
              date: new Date(TRUST_REVISION_DATE).toLocaleDateString(i18n.language),
            })}
          </p>
        </header>

        <section className="max-w-3xl mx-auto px-4 sm:px-6 pb-14">
          <div className="rounded-3xl border border-hairline bg-card/80 backdrop-blur-md px-5 py-7 sm:px-8 sm:py-9 shadow-sm">
            <div className="prose prose-sm sm:prose-base dark:prose-invert max-w-none">
              <p>{t('trust.intro')}</p>

              <h2>{t('trust.howTitle')}</h2>
              <p>{t('trust.howBody')}</p>
              <ul>
                <li>{t('trust.grounded')}</li>
                <li>{t('trust.partial')}</li>
                <li>{t('trust.abstained')}</li>
                <li>{t('trust.safetyState')}</li>
                <li>{t('trust.systemError')}</li>
              </ul>

              <h2>{t('trust.excerptsVsGuidanceTitle', 'Recorded excerpts vs. assistant guidance')}</h2>
              <p>
                {t(
                  'trust.excerptsVsGuidanceBody',
                  'Verbatim excerpts come from recorded transcripts with speaker attribution and source links, and adjacent matches are labelled "Related, not a direct answer" rather than certified answers. Any assistant-authored summary, transition, or personalized reflection is labelled separately from a teacher quotation so you can always tell them apart.',
                )}
              </p>

              <h2>{t('trust.serviceUnavailableTitle', 'When the service is unavailable')}</h2>
              <p>
                {t(
                  'trust.serviceUnavailableBody',
                  'If the teaching backend, AI model provider, or verification check is offline, unreachable, rate-limited, or unconfigured, AskMukthiGuru reports that the service or verification is unavailable rather than improvising an unsourced answer. Public guides and breathwork practices remain available even when live chat is offline.',
                )}
              </p>

              <h2>{t('trust.neverTitle')}</h2>
              <ul>
                <li>{t('trust.neverFabricate')}</li>
                <li>{t('trust.neverImpersonate')}</li>
                <li>{t('trust.neverInventSources')}</li>
              </ul>

              <h2>{t('trust.safetyTitle')}</h2>
              <p>{t('trust.safetyBody')}</p>

              <h2>{t('trust.sourcesTitle')}</h2>
              <ul>
                <li>{t('trust.teachingsAttribution')}</li>
                <li>{t('trust.transcriptSources')}</li>
                <li>{t('trust.dailySource')}</li>
                <li>
                  {t(
                    'trust.independenceNote',
                    'AskMukthiGuru is an independent companion referencing publicly available teachings — not an official channel and not endorsed by Sri Preethaji, Sri Krishnaji, or Ekam.',
                  )}
                </li>
              </ul>
              <p>
                {t('trust.rightsNote')}{' '}
                <a href={`mailto:${getPrivacyEmail()}`}>{getPrivacyEmail()}</a>.
              </p>

              <h2>{t('trust.privacyTitle')}</h2>
              <p>
                {t('trust.privacyBody')} <Link to="/privacy">{t('privacy.title')}</Link>.
              </p>
              <p>
                {t(
                  'trust.privacyHonestyBody',
                  'Keeping conversation drafts in browser storage does not mean questions stay only on your device: submitting a chat message sends it to configured backend and AI services to respond. Signed-in cloud saving, personal memory, and optional analytics each have separate controls, and optional analytics stay off unless you opt in (and stay off under Global Privacy Control).',
                )}
              </p>
              <div className="not-prose mt-3">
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
            </div>
          </div>
          <Link to="/" className="inline-flex mt-6 text-sm text-ojas-ink dark:text-ojas hover:underline">
            {t('trust.backToHome')}
          </Link>
        </section>
      </article>
    </PublicShell>
  );
};

export default TrustPage;
