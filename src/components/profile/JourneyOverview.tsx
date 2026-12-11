import { ArrowRight, BookOpen, Flame, MessageCircle, Sprout, Network, ExternalLink, ShieldCheck } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { formatRelativeTime } from '@/lib/chatStorage';
import type { MeditationStats } from '@/lib/meditationStorage';
import type { Conversation } from '@/lib/chatStorage';
import type { PersonalInsight } from '@/lib/personalInsights';
import type { NormalizedSession } from '@/lib/meditationMetrics';
import { ProfileStatTiles } from '@/components/profile/ProfileStatTiles';
import { StreakMilestoneCard } from '@/components/profile/StreakMilestoneCard';
import { FamiliarityProgressWheel, type FamiliarityLevel } from '@/components/profile/FamiliarityProgressWheel';

interface JourneyOverviewProps {
  displayName?: string;
  email?: string;
  familiarityLevel?: string;
  languageLabel?: string;
  toneLabel?: string;
  avatarDataUrl?: string | null;
  avatarUrl?: string | null;
  stats: MeditationStats;
  sessions?: NormalizedSession[];
  conversations: Conversation[];
  personalInsights: PersonalInsight[];
  metrics?: {
    totalConversations?: number;
    totalMessages?: number;
    courseCompletionPercent?: number;
  } | null;
  dailyWisdom?: {
    caption?: string | null;
    image_url?: string | null;
  } | null;
  onNavigate: (tab: 'profile' | 'memory' | 'settings') => void;
  onContinueChat: (conversationId?: string) => void;
  onPractice: () => void;
  onKnowledgeGraph?: () => void;
  onManageMemory?: () => void;
}

export const JourneyOverview = ({
  familiarityLevel,
  stats,
  sessions = [],
  conversations,
  personalInsights,
  dailyWisdom,
  onNavigate,
  onContinueChat,
  onPractice,
  onKnowledgeGraph,
  onManageMemory,
}: JourneyOverviewProps) => {
  const { t } = useTranslation();
  const handleOpenKnowledgeGraph = () => {
    if (onKnowledgeGraph) {
      onKnowledgeGraph();
    } else if (typeof window !== 'undefined') {
      window.location.href = '/knowledge-graph';
    }
  };
  const hasPracticed = stats.totalSessions > 0;
  const recentConversations = conversations.slice(0, 3);
  const insights = personalInsights.slice(0, 2);
  const hasActivity = recentConversations.length > 0 || insights.length > 0;
  const latestConversation = recentConversations[0];
  const normalizedLevel: FamiliarityLevel =
    familiarityLevel === 'advanced' || familiarityLevel === 'advanced_meditator'
      ? 'advanced_meditator'
      : familiarityLevel === 'seeker'
        ? 'seeker'
        : 'practitioner';

  return (
    <div className="space-y-6">
      {(latestConversation || onManageMemory) && (
        <div className="flex flex-col items-stretch gap-2 sm:flex-row sm:items-start">
          {latestConversation && (
            <Button
              type="button"
              className="min-h-[44px] h-auto justify-start gap-2 whitespace-normal py-2 text-start sm:justify-center"
              onClick={() => onContinueChat(latestConversation.id)}
            >
              <MessageCircle className="w-4 h-4 shrink-0" aria-hidden="true" />
              {t('chat.continueConversation', 'Continue last conversation')}
            </Button>
          )}
          {onManageMemory && (
            <Button
              type="button"
              variant="outline"
              className="min-h-[44px] h-auto justify-start gap-2 whitespace-normal py-2 text-start sm:justify-center"
              onClick={onManageMemory}
            >
              <ShieldCheck className="w-4 h-4 shrink-0" aria-hidden="true" />
              {t('learningPaths.manageConsent', 'Manage memory consent')}
            </Button>
          )}
        </div>
      )}

      {/* Today's teaching */}
      <section
        aria-labelledby="todays-teaching"
        className="relative overflow-hidden rounded-3xl border border-ojas/30 bg-gradient-to-br from-ojas/15 via-card to-ojas-light/10 p-5 sm:p-7 shadow-[0_10px_40px_-15px_hsl(var(--ojas-gold)/0.45)]"
      >
        <div className="pointer-events-none absolute -top-16 -right-16 h-48 w-48 rounded-full bg-ojas/20 blur-3xl" aria-hidden="true" />
        <div className="relative flex flex-col sm:flex-row gap-5 sm:items-center">
          {dailyWisdom?.image_url && (
            <img src={dailyWisdom.image_url} alt="" loading="lazy" className="w-full sm:w-40 aspect-[16/10] sm:aspect-square rounded-2xl object-cover ring-1 ring-ojas/30" />
          )}
          <div className="flex-1 min-w-0 space-y-3">
            <p id="todays-teaching" className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-[0.14em] text-ojas">
              <Sprout className="w-3.5 h-3.5" aria-hidden="true" />
              {t('profile.journey.wisdomOfDay', 'Wisdom of the Day')}
            </p>
            <p className="font-serif text-lg sm:text-xl leading-relaxed text-foreground">
              {dailyWisdom?.caption
                ? <>&ldquo;{dailyWisdom.caption}&rdquo;</>
                : t('profile.journey.teachingFallback')}
            </p>
            <div className="flex flex-wrap gap-2 pt-1">
              <Button size="sm" className="rounded-full bg-ojas text-primary-foreground hover:bg-ojas/90" onClick={() => onContinueChat()}>
                {t('profile.journey.askAboutTeaching', 'Explore in Chat')} <ArrowRight className="w-3.5 h-3.5 ms-1" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </div>
      </section>

      {/* Next step: exactly one card, one action. */}
      <Card className="rounded-none border-0 border-t border-hairline bg-transparent shadow-none">
        <CardHeader className="px-0 pt-6 pb-3">
          <CardTitle className="text-base font-semibold flex items-center gap-2">
            <Sprout className="w-4 h-4 text-ojas" aria-hidden="true" />
            {t('profile.journey.nextStep', 'Your next step')}
          </CardTitle>
          <CardDescription>
            {hasPracticed
              ? t('profile.journey.nextStepContinueDesc', 'Keep the rhythm going with a short practice.')
              : t('profile.journey.nextStepStartDesc', 'Begin with one small guided practice.')}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 px-0">
          <Button
            variant="outline"
            type="button"
            onClick={onPractice}
            className="group flex w-full h-auto min-h-[72px] items-center gap-4 rounded-lg border border-hairline bg-background/50 p-4 text-left whitespace-normal transition-colors hover:border-ojas/30 hover:bg-ojas/5"
          >
            <div className="w-10 h-10 rounded-xl bg-ojas/10 flex items-center justify-center shrink-0">
              {hasPracticed
                ? <Flame className="w-4 h-4 text-ojas" aria-hidden="true" />
                : <Sprout className="w-4 h-4 text-ojas" aria-hidden="true" />}
            </div>
            <div className="flex-1 min-w-0">
              <p className="font-medium text-foreground">
                {hasPracticed
                  ? t('profile.journey.continuePractice', 'Continue your practice')
                  : t('profile.journey.choosePractice', 'Choose a practice')}
              </p>
              <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground">
                {hasPracticed
                  ? t('profile.journey.seePracticeDesc', 'Return to your meditation and practice history.')
                  : t('profile.journey.choosePracticeDesc', 'Return to a guided meditation or discover a new one.')}
              </p>
            </div>
            <ArrowRight className="w-4 h-4 shrink-0 text-muted-foreground group-hover:text-ojas transition-colors" aria-hidden="true" />
          </Button>
          <Button variant="link"
            type="button"
            onClick={() => onNavigate('profile')}
            className="text-xs text-muted-foreground underline-offset-4 hover:text-ojas hover:underline"
          >
            {t('profile.journey.howPersonalizationWorks', 'How personalization works')}
          </Button>
        </CardContent>
      </Card>

      {/* Recent activity: conversations + reflections in one list. */}
      <Card className="rounded-none border-0 border-t border-hairline bg-transparent shadow-none">
        <CardHeader className="px-0 pt-6 pb-3">
          <div className="flex items-center justify-between gap-3">
            <div>
              <CardTitle className="text-base font-semibold flex items-center gap-2">
                <MessageCircle className="w-4 h-4 text-ojas" aria-hidden="true" />
                {t('profile.journey.recentActivity', 'Recent activity')}
              </CardTitle>
              <CardDescription>{t('profile.journey.pickUp', 'Pick up where you left off.')}</CardDescription>
            </div>

          </div>
        </CardHeader>
        <CardContent className="px-0">
          {hasActivity ? (
            <div className="space-y-2.5">
              {recentConversations.map((conversation) => (
                <Button
                  variant="ghost"
                  type="button"
                  key={conversation.id}
                  onClick={() => onContinueChat(conversation.id)}
                  className="flex w-full h-auto min-h-[64px] items-center gap-3 rounded-lg px-0 py-3 text-left hover:bg-ojas/5 transition-colors"
                >
                  <MessageCircle className="w-4 h-4 shrink-0 text-ojas/70" aria-hidden="true" />
                  <div className="flex-1 min-w-0">
                    <p className="font-medium text-sm text-foreground truncate">{conversation.preview || t('profile.journey.untitledConversation', 'Untitled conversation')}</p>
                    <p className="text-xs text-muted-foreground mt-1">{conversation.updatedAt ? formatRelativeTime(conversation.updatedAt) : ''}</p>
                  </div>
                </Button>
              ))}
              {insights.map((insight) => (
                <div key={insight.kind} className="flex items-start gap-3 rounded-2xl border border-hairline bg-muted/25 px-4 py-3">
                  <Sprout className="mt-0.5 h-4 w-4 shrink-0 text-ojas/70" aria-hidden="true" />
                  <p className="text-sm leading-relaxed text-foreground/90">{insight.text}</p>
                </div>
              ))}
            </div>
          ) : (
            <div className="rounded-2xl border border-dashed border-hairline px-4 py-6 text-center">
              <MessageCircle className="w-7 h-7 mx-auto text-muted-foreground/60" aria-hidden="true" />
              <p className="mt-2 text-sm text-muted-foreground">{t('profile.journey.conversationsWillAppear', 'Your conversations will appear here.')}</p>
              <Button variant="outline" size="sm" className="mt-3 rounded-xl" onClick={() => onContinueChat()}>{t('profile.journey.startFirstConversation', 'Start your first conversation')}</Button>
            </div>
          )}
        </CardContent>
      </Card>

      {/* ── Practice Overview: Stat tiles & 7-day sparkline ── */}
      <ProfileStatTiles stats={stats} sessions={sessions} />

      {/* ── Sacred Practice Milestones & Badges ── */}
      <StreakMilestoneCard
        currentStreak={stats.streakDays}
        longestStreak={stats.longestStreakDays}
      />

      {/* ── Guidance Depth & Sanskrit Lexicon ── */}
      <FamiliarityProgressWheel
        level={normalizedLevel}
        totalConversations={conversations.length}
        totalReflections={sessions.length}
      />

      {/* ── Deep dive: go further into the teachings ── */}
      <section aria-labelledby="deep-dive" className="space-y-3 border-t border-hairline pt-6">
        <div>
          <h2 id="deep-dive" className="text-base font-semibold text-foreground flex items-center gap-2">
            <BookOpen className="w-4 h-4 text-ojas" aria-hidden="true" />
            {t('profile.journey.deepDive', 'Deep dive')}
          </h2>
          <p className="text-sm text-muted-foreground">{t('profile.journey.deepDiveDesc', 'Go further: guided paths, the map of teachings, and the source.')}</p>
        </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <Link
          to="/learning-paths"
          className="group flex items-start gap-3.5 rounded-2xl border border-hairline/80 bg-card/80 p-4 transition-colors hover:border-ojas/40 focus-visible:ring-2 focus-visible:ring-ojas sm:p-5"
        >
          <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-ojas/25 bg-ojas/10 text-ojas">
            <BookOpen className="h-5 w-5" aria-hidden="true" />
          </span>
          <span className="min-w-0">
            <span className="block text-sm font-semibold text-foreground">
              {t('profile.journey.learningPaths', 'Guided learning paths')}
            </span>
            <span className="mt-1 block text-xs leading-relaxed text-muted-foreground">
              {t('profile.journey.learningPathsDesc', 'Explore reviewed teachings in a thoughtful sequence.')}
            </span>
          </span>
        </Link>
        {/* Living Wisdom Map */}
        <div
          onClick={handleOpenKnowledgeGraph}
          className="p-4 sm:p-5 rounded-2xl border border-hairline/80 bg-card/80 hover:bg-card hover:border-ojas/40 transition-all cursor-pointer shadow-xs group flex items-start gap-3.5"
          role="button"
          tabIndex={0}
          onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') handleOpenKnowledgeGraph(); }}
          aria-label="Explore Living Wisdom Map"
        >
          <div className="w-10 h-10 rounded-xl bg-ojas/10 border border-ojas/25 flex items-center justify-center shrink-0 group-hover:scale-105 transition-transform text-ojas">
            <Network className="w-5 h-5" />
          </div>
          <div className="min-w-0 flex-1">
            <h4 className="text-sm font-semibold text-foreground flex items-center justify-between gap-1.5">
              <span>{t('profile.journey.wisdomMapTitle', 'Living Wisdom Map')}</span>
              <ArrowRight className="w-3.5 h-3.5 text-muted-foreground group-hover:text-ojas group-hover:translate-x-0.5 transition-all shrink-0" />
            </h4>
            <p className="text-xs text-muted-foreground mt-1 leading-relaxed">
              {t('profile.journey.wisdomMapDesc', 'Explore the interconnected ontology of 8,750+ doctrinal concepts and teachings.')}
            </p>
          </div>
        </div>

        {/* Ekam Sanctuary Emblem & Teaching (Interactive World Centre Link) */}
        <a
          href="https://www.ekam.org"
          target="_blank"
          rel="noopener noreferrer"
          className="p-4 sm:p-5 rounded-2xl border border-ojas/25 bg-gradient-to-br from-amber-950/20 via-card to-ojas/5 hover:border-ojas/40 hover:bg-card transition-all cursor-pointer shadow-xs group flex items-start gap-3.5"
          aria-label="Visit Ekam — World Centre for Enlightenment (opens in a new tab)"
        >
          <div className="relative w-12 h-12 rounded-xl overflow-hidden shrink-0 border border-ojas/30 shadow-xs group-hover:scale-105 transition-transform">
            <img
              src="/images/ekam-golden-orb-lotus.png"
              alt="Ekam Golden Orb of Awakening"
              className="w-full h-full object-cover object-center"
              loading="lazy"
            />
          </div>
          <div className="min-w-0 flex-1 space-y-0.5">
            <div className="flex items-center justify-between gap-1.5">
              <p className="text-[10px] uppercase tracking-[0.14em] font-semibold text-ojas truncate flex items-center gap-1.5">
                <img
                  src="/images/ekam-oneness-logo.png"
                  alt="Ekam Oneness"
                  className="h-3.5 w-auto object-contain inline-block shrink-0"
                />
                <span>Ekam · World Centre</span>
              </p>
              <ExternalLink className="w-3.5 h-3.5 text-muted-foreground group-hover:text-ojas transition-colors shrink-0" />
            </div>
            <h4 className="text-sm font-semibold text-foreground">
              The Golden Orb of Awareness
            </h4>
            <p className="text-xs text-muted-foreground leading-relaxed line-clamp-2">
              In the sacred presence of the Golden Orb, inner division dissolves into the Beautiful State.
            </p>
          </div>
        </a>
      </div>
      </section>

    </div>
  );
};

export default JourneyOverview;
