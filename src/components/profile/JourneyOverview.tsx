import { ArrowRight, Flame, MessageCircle, Sprout, Network, ExternalLink } from 'lucide-react';
import { useTranslation } from 'react-i18next';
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
import { Link } from 'react-router-dom';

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
  const normalizedLevel: FamiliarityLevel =
    familiarityLevel === 'advanced' || familiarityLevel === 'advanced_meditator'
      ? 'advanced_meditator'
      : familiarityLevel === 'seeker'
        ? 'seeker'
        : 'practitioner';

  return (
    <div className="space-y-6">
      {/* 1. Primary: Your next step */}
      <section aria-labelledby="journey-next-step">
        <Card className="rounded-none border-0 bg-transparent shadow-none">
          <CardHeader className="px-0 pt-1 pb-3">
            <CardTitle id="journey-next-step" className="text-base font-semibold flex items-center gap-2">
              <Sprout className="w-4 h-4 text-ojas shrink-0" aria-hidden="true" />
              <span>{t('profile.journey.nextStep', 'Your next step')}</span>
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
              className="group flex w-full h-auto min-h-[72px] items-center gap-3 sm:gap-4 rounded-lg border border-hairline bg-background/50 p-3.5 sm:p-4 text-left whitespace-normal transition-colors hover:border-ojas/30 hover:bg-ojas/5"
            >
              <div className="w-10 h-10 rounded-xl bg-ojas/10 flex items-center justify-center shrink-0">
                {hasPracticed
                  ? <Flame className="w-4 h-4 text-ojas" aria-hidden="true" />
                  : <Sprout className="w-4 h-4 text-ojas" aria-hidden="true" />}
              </div>
              <div className="flex-1 min-w-0">
                <p className="font-medium text-foreground break-words">
                  {hasPracticed
                    ? t('profile.journey.continuePractice', 'Continue your practice')
                    : t('profile.journey.choosePractice', 'Choose a practice')}
                </p>
                <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground break-words">
                  {hasPracticed
                    ? t('profile.journey.seePracticeDesc', 'Return to your meditation and practice history.')
                    : t('profile.journey.choosePracticeDesc', 'Return to a guided meditation or discover a new one.')}
                </p>
              </div>
              <ArrowRight className="w-4 h-4 shrink-0 text-muted-foreground group-hover:text-ojas transition-colors" aria-hidden="true" />
            </Button>
            <div className="space-y-1.5">
              <Button
                variant="link"
                type="button"
                onClick={() => onNavigate('profile')}
                className="h-auto min-h-[36px] px-0 py-1 text-xs text-muted-foreground underline-offset-4 hover:text-ojas hover:underline whitespace-normal text-left justify-start"
              >
                {t('profile.journey.howPersonalizationWorks', 'How personalization works')}
              </Button>
              <p className="text-xs leading-relaxed text-muted-foreground">
                {t(
                  'profile.journey.privacySummary',
                  'Preferences and practice history stay on this device; signed-in memories and notes save to your cloud account and can be paused or deleted anytime. Personalization only shapes assistant framing — recorded teacher quotes remain word-for-word and source-linked.',
                )}
              </p>
            </div>
          </CardContent>
        </Card>
      </section>

      {/* 2. Recent activity: conversations + reflections in one list. */}
      <section aria-labelledby="journey-recent-activity">
        <Card className="rounded-none border-0 border-t border-hairline bg-transparent shadow-none">
          <CardHeader className="px-0 pt-6 pb-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0">
                <CardTitle id="journey-recent-activity" className="text-base font-semibold flex items-center gap-2">
                  <MessageCircle className="w-4 h-4 text-ojas shrink-0" aria-hidden="true" />
                  <span>{t('profile.journey.recentActivity', 'Recent activity')}</span>
                </CardTitle>
                <CardDescription>{t('profile.journey.pickUp', 'Pick up where you left off.')}</CardDescription>
              </div>
              {recentConversations.length > 0 && (
                <Button variant="ghost" size="sm" onClick={() => onContinueChat()} className="text-xs gap-1 shrink-0 min-h-[36px]">
                  {t('profile.journey.openChat', 'Open chat')} <ArrowRight className="w-3 h-3" aria-hidden="true" />
                </Button>
              )}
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
                    className="flex w-full h-auto min-h-[60px] items-center justify-start gap-3 rounded-lg px-2.5 py-3 text-left whitespace-normal hover:bg-ojas/5 transition-colors"
                  >
                    <MessageCircle className="w-4 h-4 shrink-0 text-ojas/70" aria-hidden="true" />
                    <div className="flex-1 min-w-0">
                      <p className="font-medium text-sm text-foreground break-words line-clamp-2">
                        {conversation.preview || t('profile.journey.untitledConversation', 'Untitled conversation')}
                      </p>
                      <p className="text-xs text-muted-foreground mt-1">
                        {conversation.updatedAt ? formatRelativeTime(conversation.updatedAt) : ''}
                      </p>
                    </div>
                  </Button>
                ))}
                {insights.map((insight) => (
                  <div key={insight.kind} className="flex items-start gap-3 rounded-2xl border border-hairline bg-muted/25 px-4 py-3">
                    <Sprout className="mt-0.5 h-4 w-4 shrink-0 text-ojas/70" aria-hidden="true" />
                    <p className="text-sm leading-relaxed text-foreground/90 break-words">{insight.text}</p>
                  </div>
                ))}
              </div>
            ) : (
              <div className="rounded-2xl border border-dashed border-hairline px-4 py-6 text-center">
                <MessageCircle className="w-7 h-7 mx-auto text-muted-foreground/60" aria-hidden="true" />
                <p className="mt-2 text-sm text-muted-foreground">{t('profile.journey.conversationsWillAppear', 'Your conversations will appear here.')}</p>
                <Button variant="outline" size="sm" className="mt-3 rounded-xl min-h-[40px]" onClick={() => onContinueChat()}>{t('profile.journey.startFirstConversation', 'Start your first conversation')}</Button>
              </div>
            )}
          </CardContent>
        </Card>
      </section>

      {/* 3. Compact Practice Summary: Stat tiles & 7-day circle / heatmap */}
      <section aria-labelledby="journey-practice-summary" className="border-t border-hairline pt-6 space-y-3">
        <h3 id="journey-practice-summary" className="text-sm font-semibold text-foreground tracking-tight">
          {t('profile.journey.practiceSummary', 'Practice summary')}
        </h3>
        <ProfileStatTiles stats={stats} sessions={sessions} compact />
      </section>

      {/* 4. Progressive secondary sections */}
      <section aria-labelledby="journey-secondary-sections" className="border-t border-hairline pt-6 space-y-5">
        <h3 id="journey-secondary-sections" className="text-xs uppercase tracking-[0.12em] font-medium text-muted-foreground">
          {t('profile.journey.moreToExplore', 'Milestones, guidance & exploration')}
        </h3>

        {/* Practice Milestones & Badges */}
        <StreakMilestoneCard
          currentStreak={stats.streakDays}
          longestStreak={stats.longestStreakDays}
        />

        {/* Guidance Preference & Sanskrit Lexicon */}
        <FamiliarityProgressWheel
          level={normalizedLevel}
          totalConversations={conversations.length}
          totalReflections={sessions.length}
        />

        <Link to="/learning-paths" className="block rounded-2xl border border-hairline/80 bg-card/80 p-4 sm:p-5 hover:border-ojas focus-visible:ring-2 focus-visible:ring-ojas">
          <span className="font-semibold text-foreground">{t('profile.journey.learningPaths', 'Guided learning paths')}</span>
          <span className="mt-1 block text-sm text-muted-foreground leading-relaxed">{t('profile.journey.learningPathsDesc', 'Explore reviewed teachings in a thoughtful sequence.')}</span>
        </Link>

        {/* Sacred Discovery & World Centre Links */}
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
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
                <span className="break-words">{t('profile.journey.wisdomMapTitle', 'Living Wisdom Map')}</span>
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
                <p className="text-[10px] uppercase tracking-[0.12em] font-semibold text-ojas flex flex-wrap items-center gap-1.5 min-w-0">
                  <img
                    src="/images/ekam-oneness-logo.png"
                    alt="Ekam Oneness"
                    className="h-3.5 w-auto object-contain inline-block shrink-0"
                  />
                  <span className="break-words">Ekam · World Centre</span>
                </p>
                <ExternalLink className="w-3.5 h-3.5 text-muted-foreground group-hover:text-ojas transition-colors shrink-0" />
              </div>
              <h4 className="text-sm font-semibold text-foreground break-words">
                The Golden Orb of Awareness
              </h4>
              <p className="text-xs text-muted-foreground leading-relaxed line-clamp-2">
                In the sacred presence of the Golden Orb, inner division dissolves into the Beautiful State.
              </p>
            </div>
          </a>
        </div>

        {dailyWisdom?.caption && (
          <Card className="overflow-hidden rounded-none border-0 border-t border-hairline bg-transparent shadow-none">
            <div className="flex flex-col sm:flex-row">
              {dailyWisdom.image_url ? (
                <div className="relative w-full sm:w-1/3 aspect-[16/10] sm:aspect-auto sm:min-h-[150px] overflow-hidden bg-muted/20">
                  <img src={dailyWisdom.image_url} alt="" className="w-full h-full object-cover" loading="lazy" />
                  <div className="absolute inset-0 bg-gradient-to-t sm:bg-gradient-to-r from-card/80 via-transparent to-transparent pointer-events-none" />
                </div>
              ) : null}
              <div className="flex-1 p-5 flex flex-col justify-center">
                <div className="flex items-center gap-1.5 mb-2">
                  <Sprout className="w-3.5 h-3.5 text-ojas" />
                  <span className="text-[10px] font-semibold text-ojas uppercase tracking-[0.14em]">{t('profile.journey.wisdomOfDay', 'Wisdom of the Day')}</span>
                </div>
                <p className="text-base text-foreground/90 font-serif leading-relaxed italic">&ldquo;{dailyWisdom.caption}&rdquo;</p>
              </div>
            </div>
          </Card>
        )}
      </section>
    </div>
  );
};

export default JourneyOverview;
