import { useEffect, useState } from 'react';
import { Link, useParams, useNavigate } from 'react-router-dom';
import { motion } from 'framer-motion';
import { ArrowLeft, Clock, ExternalLink, Headphones, PlayCircle, Star, Share2, Check, Play } from 'lucide-react';
import { PublicShell } from '@/components/layout/PublicShell';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { getPracticeBySlug, getLocalizedPractice } from '@/lib/practicesContent';
import { useFavorites } from '@/hooks/useFavorites';
import { recordRecentPractice } from '@/lib/favoritesStorage';
import { cn } from '@/lib/utils';
import { WisdomReflectionPractice } from '@/components/meditation/WisdomReflectionPractice';
import { usePageMeta } from '@/hooks/usePageMeta';
import { useToast } from '@/hooks/use-toast';
import { useTranslation } from 'react-i18next';
import { buildCanonical, PRODUCTION_OG_IMAGE } from '@/lib/domain';

const PracticeDetailPage = () => {
  const { slug = '' } = useParams<{ slug: string }>();
  const navigate = useNavigate();
  const practice = getPracticeBySlug(slug);
  const { isFavorited, toggle } = useFavorites();
  const { toast } = useToast();
  const { t, i18n } = useTranslation();
  const fav = practice ? isFavorited(practice.slug) : false;
  const [shareCopied, setShareCopied] = useState(false);
  const [isPlaying, setIsPlaying] = useState(false);


  // Track this as the most recently opened practice for the landing "Continue" card.
  useEffect(() => {
    if (practice) recordRecentPractice(practice.slug);
  }, [practice]);

  usePageMeta({
    title: practice ? `${practice.title} | AskMukthiGuru` : t('common.noResults'),
    description: practice ? `${practice.purpose.slice(0, 155)}` : t('common.noResults'),
    canonical: practice ? buildCanonical(`/practices/${practice.slug}`) : buildCanonical('/practices'),
    ogType: practice ? 'article' : 'website',
    ogImage: PRODUCTION_OG_IMAGE,
    jsonLd: practice
      ? {
          '@context': 'https://schema.org',
          '@type': 'HowTo',
          name: practice.title,
          description: practice.purpose,
          totalTime: practice.durationLabel,
          step: practice.howItWorks.map((text, i) => ({
            '@type': 'HowToStep',
            position: i + 1,
            text,
          })),
        }
      : undefined,
  });

  if (!practice) {
    return (
      <PublicShell title={t('common.noResults')}>
        <div className="max-w-2xl mx-auto px-4 py-16 text-center space-y-4">
          <h1 className="text-xl font-semibold text-foreground">
            {t('common.noResults')}
          </h1>
          <Button onClick={() => navigate('/practices')}>
            <ArrowLeft className="w-4 h-4 mr-2" /> {t('practices.detail.backToPractices', 'Back to practices')}
          </Button>
        </div>
      </PublicShell>
    );
  }

  // Localised copy for rendering; base `practice` remains canonical English for
  // SEO meta + JSON-LD (which must be language-neutral at server-render time).
  const lp = getLocalizedPractice(practice, t, i18n.language);

  // Build sandboxed embed URL — no autoplay, modest branding, no related videos from other channels.
  const embedSrc = practice.videoId ? `https://www.youtube-nocookie.com/embed/${practice.videoId}?modestbranding=1&rel=0` : null;
  const watchUrl = practice.videoId ? `https://www.youtube.com/watch?v=${practice.videoId}` : null;
  const audioEmbed = practice.audioId
    ? `https://www.youtube-nocookie.com/embed/${practice.audioId}?modestbranding=1&rel=0`
    : null;
  const audioWatch = practice.audioId
    ? `https://www.youtube.com/watch?v=${practice.audioId}`
    : null;

  const handleShare = async () => {
    const stepsText = lp.howItWorks.map((step, idx) => `${idx + 1}. ${step}`).join('\n');
    const benefitsText = lp.benefits.map((b) => `• ${b}`).join('\n');
    const mediaText = watchUrl ? `\n\n🎥 *Guided Video:* ${watchUrl}` : '';
    const shareText = `🧘 *${lp.title}* — ${lp.tagline} (${lp.durationLabel})\n\n📖 *How to Practice:*\n${stepsText}\n\n✨ *Key Benefits:*\n${benefitsText}${mediaText}\n\nShared via AskMukthiGuru`;
    const shareUrl = window.location.href;

    if (typeof navigator.share === 'function') {
      try {
        await navigator.share({ title: lp.title, text: shareText, url: shareUrl });
        return;
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') return;
      }
    }

    try {
      await navigator.clipboard.writeText(`${shareText}\n\n${shareUrl}`);
      setShareCopied(true);
      toast({
        title: t('common.copied'),
        description: t('practices.detail.shareFallbackDesc', 'The practice guide and link were copied to your clipboard.'),
      });
      setTimeout(() => setShareCopied(false), 2000);
    } catch (err) {
      console.debug('[PracticeDetail] Clipboard write unavailable:', err);
      toast({
        title: t('practices.detail.shareUnavailableTitle', 'Unable to share'),
        description: t('practices.detail.shareUnavailableDesc', 'Please copy the link and practice steps manually.'),
        variant: 'destructive',
      });
    }
  };

  return (
    <PublicShell title={lp.title}>
      <div className="max-w-4xl mx-auto px-4 sm:px-6 py-6 sm:py-10 space-y-6">
        <Link
          to="/practices"
          className="inline-flex items-center gap-1.5 text-sm text-muted-foreground hover:text-ojas transition-colors"
        >
          <ArrowLeft className="w-4 h-4" /> {t('practices.detail.backToPractices', 'Back to practices')}
        </Link>

        <motion.header
          initial={{ opacity: 0, y: 12 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4 }}
        >
          <div className="flex flex-wrap items-center gap-2 mb-2">
            <Badge variant="secondary" className="gap-1">
              <Clock className="w-3 h-3" /> {lp.durationLabel}
            </Badge>
            {lp.intentions.map((tag) => (
              <Badge key={tag} variant="outline">
                {tag}
              </Badge>
            ))}
          </div>
          <div className="flex items-start justify-between gap-3">
            <h1 className="text-2xl sm:text-3xl font-semibold text-foreground">
              {lp.title}
            </h1>
            <div className="flex gap-2 shrink-0">
              <Button
                variant="outline"
                size="sm"
                onClick={handleShare}
                aria-label={t('practices.detail.shareGuide', 'Share practice guide')}
                className="gap-1.5"
              >
                {shareCopied ? (
                  <>
                    <Check className="w-4 h-4 text-emerald-500" />
                    <span className="hidden sm:inline">{t('common.copied')}</span>
                  </>
                ) : (
                  <>
                    <Share2 className="w-4 h-4 text-muted-foreground" />
                    <span className="hidden sm:inline">{t('practices.detail.share')}</span>
                  </>
                )}
              </Button>
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  toggle(practice.slug);
                  toast({
                    title: fav ? t('landing.practices.removedFav') : t('landing.practices.addedFav'),
                    description: fav ? t('landing.practices.removedDesc', { title: lp.title }) : t('landing.practices.addedDesc', { title: lp.title }),
                  });
                }}
                aria-pressed={fav}
                aria-label={fav ? t('practices.detail.removeFavorite', 'Remove from favorites') : t('practices.detail.addFavorite', 'Add to favorites')}
                className="gap-1.5"
              >
                <Star className={cn('w-4 h-4', fav ? 'fill-ojas text-ojas' : 'text-muted-foreground')} />
                <span className="hidden sm:inline">{fav ? t('practices.detail.favorited', 'Favorited') : t('practices.detail.addFavorite', 'Add to favorites')}</span>
              </Button>
            </div>
          </div>
          <p className="text-sm sm:text-base text-muted-foreground mt-2">
            {lp.tagline}
          </p>
        </motion.header>

        {practice.format === 'source-reflection' ? <WisdomReflectionPractice /> : embedSrc && watchUrl && (
        <Card className="overflow-hidden">
          <CardHeader className="flex-row items-center justify-between gap-3 space-y-0">
            <h2 className="flex items-center gap-2 text-base font-semibold leading-none tracking-tight">
              <PlayCircle className="w-5 h-5 text-ojas" /> {t('practices.detail.guidedVideo', 'Guided video')}
            </h2>
            <Button asChild variant="outline" size="sm" className="gap-1.5">
              <a href={watchUrl} target="_blank" rel="noopener noreferrer">
                <ExternalLink className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">{t('practices.detail.openInYouTube')}</span>
                <span className="sm:hidden">{t('practices.detail.youtubeShort', 'YouTube')}</span>
              </a>
            </Button>
          </CardHeader>
          <CardContent>
            <div className="relative w-full overflow-hidden rounded-lg bg-black/40 ring-1 ring-border/20" style={{ paddingTop: '56.25%' }}>
              {!isPlaying && practice.videoId ? (
                <button
                  type="button"
                  className="absolute inset-0 cursor-pointer group w-full text-left"
                  onClick={() => setIsPlaying(true)}
                  aria-label={t('practices.detail.playGuidedVideo', { title: lp.title, defaultValue: `Play ${lp.title} guided video` })}
                >
                  <img
                    src={`https://img.youtube.com/vi/${practice.videoId}/hqdefault.jpg`}
                    alt={t('practices.detail.videoPreviewAlt', { title: lp.title, defaultValue: `${lp.title} Preview` })}
                    className="absolute inset-0 w-full h-full object-cover transition-transform duration-700 group-hover:scale-105"
                  />
                  {/* Subtle dark overlay */}
                  <div className="absolute inset-0 bg-black/30 group-hover:bg-black/15 transition-colors duration-500" />

                  {/* Gold aura play button */}
                  <div className="absolute inset-0 flex items-center justify-center">
                    <div className="relative flex items-center justify-center">
                      <div className="absolute inset-0 w-16 h-16 rounded-full bg-ojas/20 blur-md scale-125 group-hover:scale-150 transition-transform duration-500" />
                      <div className="w-16 h-16 rounded-full bg-gradient-to-r from-ojas to-ojas-light text-primary-foreground flex items-center justify-center shadow-2xl transition-transform duration-300 group-hover:scale-110">
                        <Play className="w-6 h-6 fill-primary-foreground text-primary-foreground ml-1" />
                      </div>
                    </div>
                  </div>
                </button>
              ) : (
                <iframe
                  className="absolute inset-0 w-full h-full"
                  src={embedSrc ? `${embedSrc}${embedSrc.includes('?') ? '&' : '?'}autoplay=1` : ''}
                  title={t('practices.detail.guidedVideoIframeTitle', { title: lp.title, defaultValue: `${lp.title} — guided video` })}
                  loading="lazy"
                  allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
                  allowFullScreen
                  referrerPolicy="strict-origin-when-cross-origin"
                />
              )}
            </div>

          </CardContent>
        </Card>
        )}

        {/* Optional audio */}
        {audioEmbed && audioWatch && (
          <Card className="overflow-hidden">
            <CardHeader className="flex-row items-center justify-between gap-3 space-y-0">
              <h2 className="flex items-center gap-2 text-base font-semibold leading-none tracking-tight">
                <Headphones className="w-5 h-5 text-prana" /> {t('practices.detail.audioVersion', 'Audio version')}
              </h2>
              <Button asChild variant="outline" size="sm" className="gap-1.5">
                <a href={audioWatch} target="_blank" rel="noopener noreferrer">
                  <ExternalLink className="w-3.5 h-3.5" />
                  <span className="hidden sm:inline">{t('practices.detail.openInYouTube')}</span>
                  <span className="sm:hidden">{t('practices.detail.youtubeShort', 'YouTube')}</span>
                </a>
              </Button>
            </CardHeader>
            <CardContent>
              <div className="relative w-full overflow-hidden rounded-lg bg-muted" style={{ paddingTop: '25%' }}>
                <iframe
                  className="absolute inset-0 w-full h-full"
                  src={audioEmbed}
                  title={t('practices.detail.audioIframeTitle', { title: lp.title, defaultValue: `${lp.title} — audio` })}
                  loading="lazy"
                  allow="accelerometer; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
                  allowFullScreen
                  referrerPolicy="strict-origin-when-cross-origin"
                />
              </div>
            </CardContent>
          </Card>
        )}

        {/* Purpose */}
        <Card>
          <CardHeader>
            <h2 className="text-base font-semibold leading-none tracking-tight">{t('practices.detail.whyPractice', 'Why practice')}</h2>
          </CardHeader>
          <CardContent>
            <p className="text-sm text-foreground/90 leading-relaxed">
              {lp.purpose}
            </p>
          </CardContent>
        </Card>

        {/* How it works */}
        <Card>
          <CardHeader>
            <h2 className="text-base font-semibold leading-none tracking-tight">{t('practices.detail.howToDoIt', 'How to do it')}</h2>
          </CardHeader>
          <CardContent>
            <ol className="space-y-4 text-sm text-foreground/90 leading-relaxed list-decimal list-inside">
              {lp.howItWorks.map((step) => {
                const match = /^(.*?)(:\s+|\s+—\s+)(.+)$/.exec(step);
                if (match) {
                  const [, heading, sep, body] = match;
                  const suffix = sep.startsWith(':') ? ':' : ' —';
                  return (
                    <li key={step} className="align-text-top">
                      <span className="font-semibold text-foreground">{heading}{suffix}</span> {body}
                    </li>
                  );
                }
                return <li key={step}>{step}</li>;
              })}
            </ol>
          </CardContent>
        </Card>

        {/* Key Benefits */}
        <Card>
          <CardHeader>
            <h2 className="text-base font-semibold leading-none tracking-tight">{t('practices.detail.keyBenefits', 'Key benefits')}</h2>
          </CardHeader>
          <CardContent>
            <ul className="space-y-3 text-sm text-foreground/90 leading-relaxed list-disc list-inside">
              {lp.benefits.map((benefit) => {
                const match = /^(.*?)(:\s+|\s+—\s+)(.+)$/.exec(benefit);
                if (match) {
                  const [, heading, sep, body] = match;
                  const suffix = sep.startsWith(':') ? ':' : ' —';
                  return (
                    <li key={benefit}>
                      <span className="font-semibold text-foreground">{heading}{suffix}</span> {body}
                    </li>
                  );
                }
                return <li key={benefit}>{benefit}</li>;
              })}
            </ul>
          </CardContent>
        </Card>

        {practice.inApp && (
          <div className="flex justify-end">
            <Button asChild className="bg-gradient-to-r from-ojas to-ojas-light text-primary-foreground">
              <Link to={practice.inApp.path}>{t('practices.detail.openInChat', practice.inApp.label)}</Link>
            </Button>
          </div>
        )}
      </div>
    </PublicShell>
  );
};

export default PracticeDetailPage;
