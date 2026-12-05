import { useTranslation } from 'react-i18next';
import { useEffect, useRef, useState } from 'react';
import { List, Loader2, Mic, MicOff, Plus, Trash2, Brain, Sprout, AlertCircle, Save, BookText, Pencil, Network, RotateCcw, Search, X, Moon, ShieldCheck } from 'lucide-react';
import { motion, AnimatePresence } from 'framer-motion';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { Badge } from '@/components/ui/badge';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog';
import { useToast } from '@/hooks/use-toast';
import {
  memoryApi,
  MemoryApiError,
  type CoreMemory,
  type GuruMemory,
  type SessionSummary,
  type ConversationContinuity,
  type UserSkill,
  type SeekerDashboard,
} from '@/lib/memoryApi';
import { useSpeechRecognition } from '@/hooks/useSpeechRecognition';
import { KGConceptMap } from '@/components/kg/KGConceptMap';
import { MemorySourceLink } from '@/components/common/MemorySourceLink';

const formatDate = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return date.toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
};

export const MemoryManager = () => {
  const { t, i18n } = useTranslation();
  const { toast } = useToast();
  const currentLang = i18n?.language || 'en';
  const [memories, setMemories] = useState<GuruMemory[]>([]);
  const [core, setCore] = useState<CoreMemory | null>(null);
  const [coreText, setCoreText] = useState('');
  const [coreSaving, setCoreSaving] = useState(false);
  const [dashboard, setDashboard] = useState<SeekerDashboard | null>(null);
  const [dreamingLoading, setDreamingLoading] = useState(false);
  const [summaries, setSummaries] = useState<SessionSummary[]>([]);
  const [conversations, setConversations] = useState<ConversationContinuity[]>([]);
  const [persona, setPersona] = useState<string>('');
  const [personaLoading, setPersonaLoading] = useState(false);
  const [skills, setSkills] = useState<UserSkill[]>([]);
  const [skillsLoading, setSkillsLoading] = useState(false);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState<string | null>(null);
  const [newText, setNewText] = useState('');
  const [adding, setAdding] = useState(false);
  const [pinAsCore, setPinAsCore] = useState(false);
  const [consentDialogOpen, setConsentDialogOpen] = useState(false);
  const [forgettingId, setForgettingId] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [clearingReflections, setClearingReflections] = useState(false);
  const [editingText, setEditingText] = useState('');
  const [editingSaving, setEditingSaving] = useState(false);
  const [hasConsent, setHasConsent] = useState<boolean | null>(null);
  const [deletingAll, setDeletingAll] = useState(false);
  const composerRef = useRef<HTMLTextAreaElement>(null);

  // Voice-to-text for the single memory composer.
  const composerLimit = pinAsCore ? 2048 : 500;
  const reflectVoice = useSpeechRecognition({
    lang: currentLang,
    useSarvam: currentLang !== 'en',
    onTranscript: (text, isFinal) => {
      if (isFinal) setNewText((prev) => (prev ? `${prev} ${text}` : text).slice(0, composerLimit));
    },
  });

  const [viewMode, setViewMode] = useState<'list' | 'graph'>('graph');

  const [listSearchQuery, setListSearchQuery] = useState('');

  const refresh = async () => {
    setLoading(true);
    setUnavailable(null);
    const [listResult, coreResult, summariesResult, conversationsResult, personaResult, skillsResult, consentResult, dashboardResult] = await Promise.allSettled([
      typeof memoryApi.listCanonical === 'function' ? memoryApi.listCanonical(1, 100) : memoryApi.list(1, 100),
      memoryApi.getCore(),
      memoryApi.getSummaries(10),
      memoryApi.getConversations(5),
      memoryApi.getPersona(),
      memoryApi.getSkills(),
      memoryApi.getConsent(),
      typeof memoryApi.getDashboard === 'function' ? memoryApi.getDashboard() : Promise.resolve(null),
    ]);
    if (listResult.status === 'fulfilled') {
      setMemories(listResult.value.memories);
    } else {
      setMemories([]);
      setUnavailable(t('memory.unavailable', 'Your saved memories are unavailable right now. Please try again.'));
    }
    if (coreResult.status === 'fulfilled') {
      setCore(coreResult.value);
      setCoreText(coreResult.value?.content ?? '');
    }
    if (summariesResult.status === 'fulfilled') {
      setSummaries(summariesResult.value);
    }
    if (conversationsResult.status === 'fulfilled') {
      setConversations(conversationsResult.value);
    }
    if (personaResult.status === 'fulfilled') {
      setPersona(personaResult.value.content ?? '');
    }
    if (skillsResult.status === 'fulfilled') {
      setSkills(skillsResult.value ?? []);
    }
    if (consentResult.status === 'fulfilled') {
      setHasConsent(consentResult.value);
    } else {
      setHasConsent(false);
    }
    if (dashboardResult.status === 'fulfilled') {
      setDashboard(dashboardResult.value);
    }
    setLoading(false);
  };

  const handleConsolidateMemories = async () => {
    setDreamingLoading(true);
    try {
      const report = await memoryApi.dream(false);
      toast({
        title: t('memory.consolidationComplete', 'Memory Consolidation Complete'),
        description: t(
          'memory.consolidationReport',
          `Evaluated ${report.active_remaining} active memories. Evicted ${report.evicted_count} ungrounded claims, resolved ${report.superseded_count} updates, pruned ${report.decayed_count} expired.`
        ),
      });
      await refresh();
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Consolidation failed.';
      toast({
        title: t('memory.consolidationFailed', 'Consolidation Failed'),
        description: msg,
        variant: 'destructive',
      });
    } finally {
      setDreamingLoading(false);
    }
  };

  const regeneratePersona = async () => {
    setPersonaLoading(true);
    try {
      const res = await memoryApi.regeneratePersona();
      setPersona(res.content ?? '');
      toast({ title: t('memory.personaRegenerated', 'Persona refreshed') });
    } catch {
      toast({ title: t('memory.personaRegenerateFailed', 'Could not refresh persona'), variant: 'destructive' });
    } finally {
      setPersonaLoading(false);
    }
  };

  const regenerateSkills = async () => {
    setSkillsLoading(true);
    try {
      const updated = await memoryApi.regenerateSkills();
      setSkills(updated ?? []);
      toast({ title: t('memory.skillsRegenerated', 'Skills refreshed') });
    } catch {
      toast({ title: t('memory.skillsRegenerateFailed', 'Could not refresh skills'), variant: 'destructive' });
    } finally {
      setSkillsLoading(false);
    }
  };

  useEffect(() => {
    refresh();

  }, []);

  const saveNewMemory = async () => {
    setAdding(true);
    try {
      const created = await memoryApi.add(newText);
      setMemories((prev) => [created, ...prev]);
      setNewText('');
      toast({ title: t('memory.memorySaved'), description: t('memory.memorySavedDesc') });
      memoryApi.reflect().then((res) => {
        if (res.status === 'ok') {
          setPersona(res.persona ?? '');
          setSkills(res.skills ?? []);
        }
      });
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not save memory.';
      toast({ title: t('memory.couldNotSave'), description: msg, variant: 'destructive' });
    } finally {
      setAdding(false);
    }
  };

  const saveGuidingNote = async () => {
    setCoreSaving(true);
    try {
      const saved = await memoryApi.setCore(newText.trim().slice(0, 2048));
      setCore(saved);
      setCoreText(saved?.content ?? newText.trim());
      setNewText('');
      setPinAsCore(false);
      toast({ title: t('memory.coreSaved'), description: t('memory.coreSavedDesc') });
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not save core memory.';
      toast({ title: t('memory.couldNotSave'), description: msg, variant: 'destructive' });
    } finally {
      setCoreSaving(false);
    }
  };

  const handleComposerSave = async () => {
    if (!newText.trim() || adding || coreSaving) return;
    // The backend receipt is authoritative for both a normal memory and the
    // core guiding note. Neither UI path may bypass the same consent contract.
    try {
      if (await memoryApi.hasConsent()) {
        if (pinAsCore) await saveGuidingNote();
        else await saveNewMemory();
        return;
      }
    } catch (err) {
      const msg = err instanceof MemoryApiError
        ? err.message
        : 'Could not verify memory consent. Please try again.';
      toast({ title: t('memory.couldNotSave', 'Could not save memory'), description: msg, variant: 'destructive' });
      return;
    }
    setConsentDialogOpen(true);
  };

  const handleConsentConfirm = async () => {
    setConsentDialogOpen(false);
    try {
      // Do not persist the memory unless the server confirms consent. The chat
      // extraction pipeline reads this same receipt and fails closed without it.
      await memoryApi.recordConsent(true);
      setHasConsent(true);
    } catch (err) {
      const msg = err instanceof MemoryApiError
        ? err.message
        : 'Could not record memory consent. Please try again.';
      toast({ title: t('memory.couldNotSave', 'Could not save memory'), description: msg, variant: 'destructive' });
      return;
    }
    if (pinAsCore) await saveGuidingNote();
    else if (newText.trim()) await saveNewMemory();
    else {
      toast({
        title: t('memory.consentApprovedTitle', 'Memory Enabled'),
        description: t('memory.consentApprovedDesc', 'Personal spiritual memory and wisdom map are now active.'),
      });
      await refresh();
    }
  };

  const handleApproveConsent = async () => {
    try {
      await memoryApi.recordConsent(true);
      setHasConsent(true);
      toast({
        title: t('memory.consentApprovedTitle', 'Memory Enabled'),
        description: t('memory.consentApprovedDesc', 'Personal spiritual memory and wisdom map are now active.'),
      });
      await refresh();
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not enable memory.';
      toast({ title: t('memory.couldNotSave', 'Could not save memory'), description: msg, variant: 'destructive' });
    }
  };

  const handleToggleConsent = async () => {
    const nextConsent = !hasConsent;
    try {
      await memoryApi.recordConsent(nextConsent);
      setHasConsent(nextConsent);
      toast({
        title: nextConsent
          ? t('memory.consentActiveTitle', 'Memory Active')
          : t('memory.consentPausedTitle', 'Memory Paused'),
        description: nextConsent
          ? t('memory.consentActiveDesc', 'Personal spiritual memory and wisdom map are now active.')
          : t('memory.consentPausedDesc', 'Personal spiritual memory and wisdom map collection are paused.'),
      });
      await refresh();
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not update memory status.';
      toast({ title: t('memory.couldNotUpdate', 'Could not update memory'), description: msg, variant: 'destructive' });
    }
  };

  const handleDeleteAll = async () => {
    if (deletingAll) return;
    setDeletingAll(true);
    try {
      await memoryApi.deleteAll();
      await memoryApi.recordConsent(false);
      setMemories([]);
      setCore(null);
      setCoreText('');
      setHasConsent(false);
      toast({
        title: t('memory.erasedTitle', 'Memories Erased'),
        description: t(
          'memory.erasedDesc',
          'All personal memories and wisdom map connections have been permanently erased.',
        ),
      });
      await refresh();
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not erase all memories.';
      toast({ title: t('memory.couldNotErase', 'Could not erase memories'), description: msg, variant: 'destructive' });
    } finally {
      setDeletingAll(false);
    }
  };

  const handleEdit = async (id: string) => {
    if (!editingText.trim() || editingSaving) return;
    setEditingSaving(true);
    try {
      await memoryApi.edit(id, editingText.trim());
      setMemories((prev) => prev.map((m) => m.id === id ? { ...m, content: editingText.trim() } : m));
      setEditingId(null);
      setEditingText('');
      toast({ title: t('memory.updated', 'Memory updated') });
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not update memory.';
      toast({ title: t('memory.couldNotUpdate', 'Could not update memory'), description: msg, variant: 'destructive' });
    } finally {
      setEditingSaving(false);
    }
  };

  const handleForget = async (id: string) => {
    setForgettingId(id);
    try {
      await memoryApi.forget(id);
      setMemories((prev) => prev.filter((m) => m.id !== id));
      toast({ title: t('memory.forgotten'), description: t('memory.forgottenDesc') });
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not forget memory.';
      toast({ title: t('memory.couldNotForget'), description: msg, variant: 'destructive' });
    } finally {
      setForgettingId(null);
    }
  };

  const handleForgetAllReflections = async () => {
    if (clearingReflections) return;
    setClearingReflections(true);
    try {
      await memoryApi.forgetAllReflections();
      setMemories([]);
      toast({ title: t('memory.reflectionsCleared', 'Reflections cleared') });
    } catch (err) {
      const msg = err instanceof MemoryApiError ? err.message : 'Could not clear reflections.';
      toast({ title: t('memory.couldNotClear', 'Could not clear reflections'), description: msg, variant: 'destructive' });
    } finally {
      setClearingReflections(false);
    }
  };

  const renderGraph = () => hasConsent !== true ? (
    // The approval banner at the top of this tab already asks for consent; do not ask again here.
    <p className="flex items-center gap-2 rounded-2xl border border-hairline bg-muted/30 px-4 py-3 text-sm text-muted-foreground">
      <Network className="h-4 w-4 shrink-0 text-ojas" aria-hidden="true" />
      {t('memory.graphNeedsApproval', 'Approve memory above and your map will appear here as you reflect.')}
    </p>
  ) : (
    <div className="overflow-hidden rounded-2xl border border-hairline bg-card">
      <KGConceptMap
        initialQuery=""
        embedded
        scope="personal"
        hasConsent={hasConsent}
        onApproveConsent={handleConsentConfirm}
      />
    </div>
  );

  if (loading) {
    return (
      <Card className="rounded-2xl border-hairline shadow-sm">
        <CardContent className="py-12 flex flex-col items-center justify-center gap-3" role="status" aria-label={t('common.loading', 'Loading…')}>
          <Loader2 className="w-6 h-6 text-ojas animate-spin" aria-hidden="true" />
          <p className="text-sm text-muted-foreground">{t('memory.loading', 'Loading your memories…')}</p>
        </CardContent>
      </Card>
    );
  }

  if (unavailable) {
    return (
      <Card className="rounded-2xl border-hairline shadow-sm">
        <CardHeader>
          <CardTitle className="text-lg flex items-center gap-2">
            <Brain className="w-5 h-5 text-ojas" aria-hidden="true" /> {t('memory.memory', 'Memory')}
          </CardTitle>
          <CardDescription>{t('memory.memoryDesc', 'Your saved reflections and personal context.')}</CardDescription>
        </CardHeader>
        <CardContent>
          <div className="flex gap-3 p-4 rounded-2xl bg-muted/30 border border-hairline">
            <AlertCircle className="w-5 h-5 text-muted-foreground shrink-0" aria-hidden="true" />
            <p className="text-sm text-muted-foreground">{unavailable}</p>
          </div>
          <Button variant="outline" size="sm" className="mt-4 rounded-xl" onClick={() => void refresh()}>
            {t('common.retry', 'Retry')}
          </Button>
        </CardContent>
      </Card>
    );
  }

  // Owner rule: user-added ("explicit") memories never render in the memory
  // section — this tab shows auto-extracted teachings context only. Explicit
  // saves still persist server-side (Second Brain owns them).
  const filteredMemories = memories.filter(
    (m) =>
      m.source !== 'explicit' &&
      m.content.toLowerCase().includes(listSearchQuery.toLowerCase())
  );
  const visibleCount = filteredMemories.length;
  const showRemembers = persona.trim().length > 0 || skills.length > 0 || summaries.length > 0;

  const focusComposer = () => {
    composerRef.current?.focus();
    composerRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  };

  return (
    <div className="space-y-6">

      {/* ── Privacy, Saving & Teaching Transparency ──────────────────────── */}
      <div className="rounded-2xl border border-hairline bg-muted/25 px-4 py-3 text-xs text-muted-foreground leading-relaxed space-y-1">
        <p className="font-medium text-foreground">
          {t('memory.transparencyTitle', 'What is saved, how consent works, and how teachings stay accurate')}
        </p>
        <p>
          {t(
            'memory.transparencyBody',
            'Only when memory is active do reflections, your guiding note, and personal wisdom map links save to your signed-in cloud account; device settings stay local. Pausing stops new memory capture from chat, and you can edit, export, or erase everything anytime. Saved memory only shapes assistant framing — recorded teacher quotes always stay word-for-word and source-linked.',
          )}
        </p>
      </div>

      {/* ── Approval Notification Banner ─────────────────────────────────── */}
      {hasConsent !== true && (
        <div className="bg-gradient-to-r from-ojas/10 via-ojas/5 to-background border border-ojas/25 rounded-2xl p-4 shadow-sm">
          <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
            <div className="flex items-start gap-3">
              <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-ojas/30 bg-ojas/10 text-ojas">
                <Sprout className="h-5 w-5" />
              </div>
              <div className="space-y-1">
                <div className="flex items-center gap-2 flex-wrap">
                  <h3 className="text-sm font-semibold text-foreground font-display">
                    {t('memory.pausedTitle', 'Personal Spiritual Memory is Paused / Not Approved')}
                  </h3>
                  <Badge variant="outline" className="border-ojas/30 bg-ojas/5 text-ojas text-[10px] font-medium">
                    {t('memory.privateEncrypted', 'Private & Encrypted')}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground leading-relaxed max-w-2xl font-sans">
                  {t(
                    'memory.pausedDesc',
                    'Allow Mukthi Guru to remember your reflections and inquiries across conversations to weave your Personal Wisdom Map. Your data is private, encrypted, and never used to train public AI models.',
                  )}
                </p>
              </div>
            </div>
            <Button
              onClick={handleApproveConsent}
              className="rounded-xl bg-ojas hover:bg-ojas-dark text-primary-foreground font-semibold shadow-md shrink-0 text-xs sm:self-center"
            >
              <Sprout className="w-3.5 h-3.5 mr-1.5" />
              {t('memory.approveAndEnable', 'Approve & Enable Memory')}
            </Button>
          </div>
        </div>
      )}

      {/* ── Layer 4: Seeker Core Dashboard (Preemptively Loaded Context) ────── */}
      {dashboard && (
        <Card className="rounded-2xl border-hairline shadow-sm bg-gradient-to-br from-card via-card to-ojas/5">
          <CardHeader className="pb-3">
            <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
              <div>
                <CardTitle className="text-lg flex items-center gap-2">
                  <ShieldCheck className="w-5 h-5 text-ojas" aria-hidden="true" />
                  {t('memory.seekerDashboard', 'Seeker Core Dashboard')}
                </CardTitle>
                <CardDescription>
                  {t('memory.seekerDashboardDesc', 'Layer 4 minimal context (≤120 tokens) safely preloaded on every turn.')}
                </CardDescription>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={handleConsolidateMemories}
                disabled={dreamingLoading}
                className="h-8 px-3 rounded-xl text-xs border-ojas/30 hover:bg-ojas/10 text-ojas self-start sm:self-center"
              >
                {dreamingLoading ? (
                  <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" aria-hidden="true" />
                ) : (
                  <Moon className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
                )}
                {t('memory.consolidateNow', 'Consolidate Memories')}
              </Button>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div className="p-3 rounded-xl bg-muted/40 border border-hairline">
                <span className="text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
                  {t('memory.spiritualStage', 'Spiritual Stage')}
                </span>
                <p className="text-sm font-semibold capitalize text-foreground mt-0.5">
                  {dashboard.spiritual_stage}
                </p>
              </div>
              <div className="p-3 rounded-xl bg-muted/40 border border-hairline">
                <span className="text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
                  {t('memory.preferredLanguage', 'Preferred Language')}
                </span>
                <p className="text-sm font-semibold text-foreground mt-0.5">
                  {dashboard.preferred_language.toUpperCase()}
                </p>
              </div>
              <div className="p-3 rounded-xl bg-muted/40 border border-hairline">
                <span className="text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
                  {t('memory.lastConsolidated', 'Last Consolidated')}
                </span>
                <p className="text-sm font-semibold text-foreground mt-0.5">
                  {formatDate(dashboard.last_consolidated_at)}
                </p>
              </div>
            </div>

            {dashboard.active_inquiry && (
              <div className="p-3 rounded-xl bg-muted/40 border border-hairline">
                <span className="text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
                  {t('memory.currentInquiry', 'Active Inquiry / Obstacle')}
                </span>
                <p className="text-sm text-foreground/90 mt-0.5">
                  {dashboard.active_inquiry}
                </p>
              </div>
            )}

            {dashboard.active_practices && dashboard.active_practices.length > 0 && (
              <div className="space-y-1.5">
                <span className="text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
                  {t('memory.activePractices', 'Active Sadhana / Practices')}
                </span>
                <div className="flex flex-wrap gap-1.5">
                  {dashboard.active_practices.map((practice, idx) => (
                    <Badge key={idx} variant="secondary" className="text-xs px-2.5 py-0.5 rounded-lg">
                      {practice}
                    </Badge>
                  ))}
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {/* ── What the guru remembers (persona + skills + reflections, merged) */}
      {showRemembers && (
        <Card className="rounded-2xl border-hairline shadow-sm">
          <CardHeader>
            <CardTitle className="text-lg flex items-center gap-2">
              <Sprout className="w-5 h-5 text-ojas" aria-hidden="true" /> {t('memory.guruRemembers', 'What the guru remembers')}
            </CardTitle>
            <CardDescription>
              {t('memory.guruRemembersDesc', 'A living portrait drawn from your saved memories — refreshed as you share more.')}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-5">
            {persona.trim() && (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold uppercase tracking-[0.12em] text-muted-foreground">{t('memory.persona', 'Persona')}</h3>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={regeneratePersona}
                    disabled={personaLoading}
                    className="h-8 px-3 rounded-xl text-xs"
                  >
                    {personaLoading ? (
                      <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" aria-hidden="true" />
                    ) : (
                      <RotateCcw className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
                    )}
                    {t('memory.regenerate', 'Regenerate')}
                  </Button>
                </div>
                <div className="prose prose-sm max-w-none text-muted-foreground whitespace-pre-wrap font-sans dark:prose-invert">
                  {persona}
                </div>
              </div>
            )}

            {skills.length > 0 && (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold uppercase tracking-[0.12em] text-muted-foreground">
                    {t('memory.skills', 'Skills')} · {skills.length}
                  </h3>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={regenerateSkills}
                    disabled={skillsLoading}
                    className="h-8 px-3 rounded-xl text-xs"
                  >
                    {skillsLoading ? (
                      <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" aria-hidden="true" />
                    ) : (
                      <RotateCcw className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
                    )}
                    {t('memory.regenerate', 'Regenerate')}
                  </Button>
                </div>
                <p className="text-xs text-muted-foreground">{t('memory.skillsDesc', 'Skills and techniques identified from your practice')}</p>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  {skills.map((sk) => (
                    <div key={sk.id ?? sk.name} className="p-3 rounded-2xl bg-muted/30 border border-hairline space-y-1.5">
                      <div className="flex items-center justify-between">
                        <span className="text-sm font-semibold text-foreground">{sk.name}</span>
                        <span className="text-[10px] text-muted-foreground">
                          {t('memory.proficiency', 'Proficiency')}: {Math.round((sk.proficiency ?? 0) * 100)}%
                        </span>
                      </div>
                      <p className="text-xs text-muted-foreground line-clamp-2">{sk.description}</p>
                      <div className="w-full h-1 bg-muted rounded-full overflow-hidden">
                        <div
                          className="h-full bg-emerald-500/70 rounded-full transition-all"
                          style={{ width: `${Math.round((sk.proficiency ?? 0) * 100)}%` }}
                        />
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {summaries.length > 0 && (
              <div className="space-y-2">
                <h3 className="text-xs font-semibold uppercase tracking-[0.12em] text-muted-foreground">
                  {t('memory.sessionReflections', 'Session reflections')} · {summaries.length}
                </h3>
                <ul className="space-y-3">
                  {summaries.map((s) => (
                    <li
                      key={s.id}
                      className="p-3 rounded-2xl bg-prana/5 border border-prana/10"
                    >
                      <p className="text-sm text-foreground/90 leading-relaxed italic">
                        "{s.summary}"
                      </p>
                      <p className="text-xs text-muted-foreground mt-2">
                        {formatDate(s.created_at)}
                      </p>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {/* ── Composer: one box for remembering (memory or guiding note) ───── */}
      <Card className="rounded-2xl border-hairline shadow-sm">
        <CardHeader>
          <CardTitle className="text-lg flex items-center gap-2">
            <Brain className="w-5 h-5 text-ojas" aria-hidden="true" /> {t('memory.rememberThis', 'What should the guru remember?')}
          </CardTitle>
          <CardDescription>
            {t('memory.rememberThisDesc', 'Share a reflection to save it. Pin it to also keep it as your guiding note.')}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          {coreText.trim() && (
            <p className="text-xs text-muted-foreground rounded-2xl border border-hairline bg-muted/30 px-4 py-2.5 line-clamp-2">
              <span className="font-semibold text-foreground/80">{t('memory.guidingNote', 'Guiding note')}: </span>
              {coreText.trim()}
            </p>
          )}
          <Textarea
            ref={composerRef}
            value={newText}
            onChange={(e) => setNewText(e.target.value.slice(0, composerLimit))}
            placeholder={t('memory.reflectPlaceholder', 'Share a reflection to save it…')}
            rows={3}
            maxLength={composerLimit}
            disabled={adding || coreSaving}
          />
          {reflectVoice.isListening && (reflectVoice.transcript || reflectVoice.interimTranscript) && (
            <div className="p-2 bg-emerald-500/10 border border-emerald-500/20 rounded-md text-xs text-foreground mt-2 animate-pulse">
              {reflectVoice.transcript} <span className="text-muted-foreground italic">{reflectVoice.interimTranscript}</span>
            </div>
          )}
          <div className="flex flex-wrap justify-between items-center gap-3">
            <div className="flex items-center gap-3">
              <button
                type="button"
                onClick={() => reflectVoice.isListening ? reflectVoice.stopListening() : void reflectVoice.startListening()}
                disabled={!reflectVoice.isSupported || adding || coreSaving}
                aria-label={reflectVoice.isListening ? t('chat.stopRecording', 'Stop recording') : t('chat.startVoiceInput', 'Start voice input')}
                className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-ojas disabled:opacity-40 min-h-[36px]"
              >
                {reflectVoice.isListening ? <MicOff className="w-3.5 h-3.5" /> : <Mic className="w-3.5 h-3.5" />}
                {reflectVoice.isListening ? t('chat.inputPlaceholderListening', 'Speak now…') : t('chat.startVoiceInput', 'Start voice input')}
              </button>
              <label className="inline-flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer min-h-[36px]">
                <input
                  type="checkbox"
                  checked={pinAsCore}
                  onChange={(e) => setPinAsCore(e.target.checked)}
                  disabled={adding || coreSaving}
                  className="w-4 h-4 rounded accent-ojas"
                />
                {t('memory.pinAsGuidingNote', 'Pin as guiding note')}
              </label>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-xs text-muted-foreground">
                {newText.length}/{composerLimit}
              </span>
              <Button
                size="sm"
                onClick={handleComposerSave}
                disabled={!newText.trim() || adding || coreSaving}
                className="rounded-xl min-h-[40px]"
              >
                {(adding || coreSaving) ? (
                  <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                ) : (
                  <Plus className="w-4 h-4 mr-2" />
                )}
                {t('memory.saveMemory', 'Save memory')}
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* ── Episodic Memories ──────────────────────────────────────────── */}
      <Card className="rounded-2xl border-hairline shadow-sm">
        <CardHeader>
          <div className="flex items-center justify-between flex-wrap gap-3">
            <div className="flex items-center gap-2 flex-wrap">
              <CardTitle className="text-lg flex items-center gap-2 font-display font-semibold tracking-tight text-foreground">
                <Brain className="w-5 h-5 text-ojas" aria-hidden="true" /> {t('memory.memories', 'Memories')}
                <Badge variant="secondary" className="font-display">
                  {visibleCount}
                </Badge>
              </CardTitle>

              {/* Status Pill */}
              {hasConsent === true ? (
                <button
                  type="button"
                  onClick={handleToggleConsent}
                  className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-medium border border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 hover:bg-emerald-500/20 transition-colors"
                  title={t('memory.pauseConsentTooltip', 'Click to pause personal memory collection')}
                >
                  <span className="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" />
                  <span>{t('memory.statusActive', '🟢 Active')}</span>
                </button>
              ) : (
                <button
                  type="button"
                  onClick={handleToggleConsent}
                  className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-medium border border-amber-500/30 bg-amber-500/10 text-amber-600 dark:text-amber-400 hover:bg-amber-500/20 transition-colors"
                  title={t('memory.enableConsentTooltip', 'Click to enable personal memory collection')}
                >
                  <span>{t('memory.statusPaused', '⏸️ Paused')}</span>
                </button>
              )}
            </div>

            <div className="flex items-center gap-2">
              {/* Delete Entirely AlertDialog */}
              <AlertDialog>
                <AlertDialogTrigger asChild>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-8 px-2.5 text-xs text-muted-foreground hover:text-destructive hover:bg-destructive/10"
                    disabled={deletingAll}
                  >
                    {deletingAll ? (
                      <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" />
                    ) : (
                      <Trash2 className="w-3.5 h-3.5 mr-1.5" />
                    )}
                    <span>{t('memory.deleteEntirely', 'Delete Entirely')}</span>
                  </Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                  <AlertDialogHeader>
                    <AlertDialogTitle>
                      {t('memory.deleteAllTitle', 'Erase All Memories & Wisdom Map?')}
                    </AlertDialogTitle>
                    <AlertDialogDescription>
                      {t(
                        'memory.deleteAllDescription',
                        'This permanently deletes all your personal reflections, guiding notes, and knowledge graph connections across Qdrant, Neo4j, and Supabase. This action cannot be undone.',
                      )}
                    </AlertDialogDescription>
                  </AlertDialogHeader>
                  <AlertDialogFooter>
                    <AlertDialogCancel>{t('common.cancel', 'Cancel')}</AlertDialogCancel>
                    <AlertDialogAction
                      onClick={() => void handleDeleteAll()}
                      className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                    >
                      {t('common.delete', 'Delete')}
                    </AlertDialogAction>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>

              <div className="flex gap-1">
                <Button
                  variant={viewMode === 'list' ? 'default' : 'outline'}
                  size="sm"
                  onClick={() => setViewMode('list')}
                  className="h-8 px-2 font-display"
                  title={t('memory.listView')}
                >
                  <List className="w-4 h-4" />
                </Button>
                <Button
                  variant={viewMode === 'graph' ? 'default' : 'outline'}
                  size="sm"
                  onClick={() => setViewMode('graph')}
                  className="h-8 px-2 font-display"
                  title={t('memory.graphView')}
                >
                  <Network className="w-4 h-4" />
                </Button>
              </div>
            </div>
          </div>
          <CardDescription className="font-sans text-xs mt-1">
            {t('memory.graphDesc')}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-6">
          {viewMode === 'graph' ? (
            renderGraph()
          ) : (
            <div className="space-y-4">
              {/* Memories List Search */}
              {visibleCount > 0 && (
                <div className="relative w-full max-w-[320px]">
                  <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted-foreground" />
                  <input
                    type="text"
                    placeholder={t('memory.searchPlaceholder', 'Search memories...')}
                    value={listSearchQuery}
                    onChange={(e) => setListSearchQuery(e.target.value)}
                    className="w-full pl-8 pr-7 py-1.5 rounded-xl border border-hairline bg-background text-foreground text-xs focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ojas"
                  />
                  {listSearchQuery && (
                    <button
                      type="button"
                      onClick={() => setListSearchQuery('')}
                      aria-label="Clear search query"
                      className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 rounded"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  )}
                </div>
              )}

              {filteredMemories.length === 0 ? (
                <div className="flex flex-col sm:flex-row items-center justify-between gap-3 rounded-2xl border border-dashed border-hairline px-4 py-5">
                  <p className="text-sm text-muted-foreground">
                    {listSearchQuery
                      ? t('memory.noMatchFound', 'No memories match your search.')
                      : t('memory.noMemoriesYet', 'Nothing saved yet — add your first memory above.')}
                  </p>
                  {!listSearchQuery && (
                    <Button variant="outline" size="sm" className="rounded-xl shrink-0 min-h-[40px]" onClick={focusComposer}>
                      <Plus className="w-4 h-4 mr-1.5" />
                      {t('memory.addFirstMemory', 'Add a memory')}
                    </Button>
                  )}
                </div>
              ) : (
                <ul className="space-y-2">
                  <AnimatePresence initial={false}>
                    {filteredMemories.map((m) => (
                      <motion.li
                        key={m.id}
                        initial={{ opacity: 0, y: -4 }}
                        animate={{ opacity: 1, y: 0 }}
                        exit={{ opacity: 0, height: 0 }}
                        className="flex gap-3 p-3 rounded-2xl bg-ojas/5 border border-ojas/10 items-start"
                      >
                        <div className="flex-1 min-w-0">
                          {editingId === m.id ? (
                            <div className="space-y-2">
                              <Textarea
                                value={editingText}
                                onChange={(e) => setEditingText(e.target.value.slice(0, 2048))}
                                maxLength={2048}
                                rows={3}
                                aria-label={t('memory.editAria', 'Correct memory')}
                              />
                              <div className="flex gap-2">
                                <Button size="sm" onClick={() => handleEdit(m.id)} disabled={editingSaving || !editingText.trim()}>
                                  {editingSaving ? <Loader2 className="w-3 h-3 mr-1 animate-spin" /> : <Save className="w-3 h-3 mr-1" />}
                                  {t('common.save')}
                                </Button>
                                <Button size="sm" variant="ghost" onClick={() => { setEditingId(null); setEditingText(''); }}>
                                  {t('common.cancel', 'Cancel')}
                                </Button>
                              </div>
                            </div>
                          ) : (
                            <p className="text-sm text-foreground/90 leading-relaxed font-serif">
                              "{m.content}"
                            </p>
                          )}
                          <div className="flex items-center gap-2 mt-1.5 flex-wrap">
                            <span className="text-xs text-muted-foreground">
                              {formatDate(m.created_at)}
                            </span>
                            {m.source === 'explicit' ? (
                              // Unreachable by owner rule (explicit filtered
                              // above); kept as a labeled dead-end so a future
                              // regression shows "You added" instead of lying.
                              <Badge variant="outline" className="text-xs">
                                {t('memory.youAdded', 'You added')}
                              </Badge>
                            ) : (
                              <Badge variant="secondary" className="text-xs">
                                {t('memory.autoExtracted', 'Auto-extracted')}
                              </Badge>
                            )}
                            <MemorySourceLink source={m.source_ref} />
                            {typeof m.decay_score === 'number' && (
                              <span
                                className="text-xs text-muted-foreground"
                                title={t('memory.retentionTooltip', 'Fades from memory over time unless reinforced')}
                              >
                                {t('memory.retention', 'Retention')}: {Math.round(m.decay_score * 100)}%
                              </span>
                            )}
                          </div>
                        </div>
                        {editingId !== m.id && (
                          <Button
                            variant="ghost"
                            size="icon"
                            className="shrink-0 text-muted-foreground hover:text-foreground"
                            onClick={() => { setEditingId(m.id); setEditingText(m.content); }}
                            aria-label={t('memory.editAria', 'Correct memory')}
                          >
                            <Pencil className="w-4 h-4" />
                          </Button>
                        )}
                        <AlertDialog>
                          <AlertDialogTrigger asChild>
                            <Button
                              variant="ghost"
                              size="icon"
                              className="shrink-0 text-muted-foreground hover:text-destructive"
                              disabled={forgettingId === m.id}
                              aria-label={t('memory.forgetAria')}
                            >
                              {forgettingId === m.id ? (
                                <Loader2 className="w-4 h-4 animate-spin" />
                              ) : (
                                <Trash2 className="w-4 h-4" />
                              )}
                            </Button>
                          </AlertDialogTrigger>
                          <AlertDialogContent>
                            <AlertDialogHeader>
                              <AlertDialogTitle>{t('memory.forgetTitle')}</AlertDialogTitle>
                              <AlertDialogDescription>
                                "{m.content}"
                                <br />
                                <br />
                                {t('memory.forgetWarning')}
                              </AlertDialogDescription>
                            </AlertDialogHeader>
                            <AlertDialogFooter>
                              <AlertDialogCancel>{t('common.keep')}</AlertDialogCancel>
                              <AlertDialogAction onClick={() => handleForget(m.id)}>
                                {t('memory.forgetBtn')}
                              </AlertDialogAction>
                            </AlertDialogFooter>
                          </AlertDialogContent>
                        </AlertDialog>
                      </motion.li>
                    ))}
                  </AnimatePresence>
                </ul>
              )}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Consent dialog for first-time memory saves */}
      <AlertDialog open={consentDialogOpen} onOpenChange={setConsentDialogOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('memory.consentTitle', 'Save this memory?')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('memory.consentDesc', 'Saved memories help personalize your guidance. You can review or forget them anytime from this page.')}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel', 'Cancel')}</AlertDialogCancel>
            <AlertDialogAction onClick={() => void handleConsentConfirm()}>
              {t('memory.consentConfirm', 'Save memory')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
};
