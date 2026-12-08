import { useTranslation } from 'react-i18next';
import { forwardRef } from 'react';
import { motion } from 'framer-motion';
import { ExternalLink, Heart, Sprout } from 'lucide-react';
import { Link } from 'react-router-dom';
import { openCookieSettings } from '@/lib/cookieConsent';

export const Footer = forwardRef<HTMLElement>((_, ref) => {
  const { t } = useTranslation();
  return (
    <footer ref={ref} className="py-12 pb-[calc(3rem+env(safe-area-inset-bottom))] relative overflow-hidden border-t border-border bg-muted/30">
      <div className="relative z-10 container mx-auto px-6">
        <div className="flex flex-col items-center text-center">
          {/* Logo */}
          <motion.div
            initial={{ opacity: 0, y: 20 }}
            whileInView={{ opacity: 1, y: 0 }}
            viewport={{ once: true }}
            className="flex items-center gap-2 mb-4"
          >
            <Sprout className="w-6 h-6 text-ojas" />
            <span className="text-h3 text-gradient-gold">{t('nav.appName')}</span>
          </motion.div>

          {/* Tagline */}
          <p className="text-body-sm mb-6 max-w-md">
            {t('landing.footer.tagline')}
          </p>

          {/* Links */}
          <div className="flex flex-wrap justify-center gap-x-6 gap-y-2 mb-8">
            <Link to="/" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('nav.home')}
            </Link>
            <Link to="/chat" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('nav.chat')}
            </Link>
            <Link to="/practices" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('nav.practices')}
            </Link>
            <Link to="/launch" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('launchUpdates.title', 'Launch updates')}
            </Link>
            <Link to="/guides/ai-spiritual-companion" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('nav.aiMeditationGuide')}
            </Link>
            <a href="/#gurus" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('nav.about')}
            </a>
            <a
              href="https://www.ekam.org"
              target="_blank"
              rel="noopener noreferrer"
              className="text-caption hover:text-foreground transition-colors inline-flex items-center gap-1.5"
              aria-label={t('common.visitEkam', 'Visit Ekam World Centre')}
              title={t('common.visitEkam', 'Visit Ekam World Centre')}
            >
              <img
                src="/images/ekam-oneness-logo.png"
                alt="Ekam Oneness"
                className="h-3.5 w-auto object-contain inline-block shrink-0"
              />
              <span>Ekam (World Centre)</span>
              <ExternalLink className="w-3 h-3 text-muted-foreground/60" aria-hidden="true" />
            </a>
            <Link to="/terms" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('terms.title')}
            </Link>
            <Link to="/privacy" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('privacy.title')}
            </Link>
            <Link to="/trust" className="text-caption hover:text-foreground transition-colors inline-flex min-h-11 items-center">
              {t('trust.title')}
            </Link>
            <button
              type="button"
              onClick={() => openCookieSettings()}
              className="text-caption hover:text-foreground transition-colors cursor-pointer underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-sm inline-flex min-h-11 items-center"
            >
              {t('common.cookieSettings', 'Cookie settings')}
            </button>
          </div>

          {/* Disclaimer */}
          <div className="text-caption max-w-lg mb-6 bg-muted/50 rounded-lg p-3">
            <p>{t('landing.footer.disclaimer')}</p>
          </div>

          {/* Copyright */}
          <div className="flex items-center gap-1 text-caption">
            <span>{t('landing.footer.madeWith')}</span>
            <Heart className="w-4 h-4 text-ojas fill-ojas" />
            <span>{t('landing.footer.forSeekers')}</span>
          </div>

        </div>
      </div>
    </footer>
  );
});

Footer.displayName = 'Footer';
