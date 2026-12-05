import { quoteLang } from '@/lib/quoteLang';
import { RELATED_NOT_DIRECT_LABEL } from '@/lib/relatedLabel';
import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import { AlertTriangle, CheckCircle2, Clock, Phone, Play, Search } from 'lucide-react';
import { PublicShell } from '@/components/layout/PublicShell';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Label } from '@/components/ui/label';
import { Card } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { BrandedSpinner } from '@/components/common/BrandedSpinner';
import { DiscourseVideoModal, type DiscourseCitation } from '@/components/chat/CitationCard';
import { EngagementCard } from '@/components/chat/InlineActions';
import {
  queryFirstPerson,
  fetchTeachingsLibrary,
  FirstPersonError,
  type FirstPersonErrorCode,
  type FirstPersonResponse,
  type FirstPersonCitation,
  type TeachingsLibraryItem,
  type TeachingsLibraryResponse,
} from '@/lib/firstPersonService';
import { normalizeCitations, resolveAttributionLabel } from '@/lib/chat/types';
import { GuruTeachingCard } from '@/components/chat/ChatMessage';

// Mirrors backend/app/api/first_person.py FirstPersonQueryRequest.query (max_length=2000).
const MAX_QUERY_LENGTH = 2000;
const DEFAULT_LIBRARY_LIMIT = 12;

type TeacherWordsMode = 'ask' | 'library';

const ROLE_OPTIONS = [
  { value: 'all', label: 'All roles' },
  { value: 'direct', label: 'Direct' },
  { value: 'challenge', label: 'Challenge' },
  { value: 'insight', label: 'Insight' },
  { value: 'practice', label: 'Practice' },
  { value: 'reflection', label: 'Reflection' },
] as const;

const ERROR_MESSAGES: Record<FirstPersonErrorCode, string> = {
  disabled: "This feature isn't enabled on this deployment yet.",
  rate_limited: 'Too many requests — please wait a moment and try again.',
  unavailable: 'This feature is temporarily unavailable. Please try again shortly.',
  invalid_response: 'Something unexpected happened. Please try again.',
  network: 'Could not reach the backend. Check your connection and try again.',
};

interface ErrorState {
  code: FirstPersonErrorCode;
  message: string;
  retryAfterSeconds?: number;
}

interface LibraryFilters {
  q: string;
  topic: string;
  teacher: string;
  pedagogicalRole: string;
}

const INITIAL_LIBRARY_FILTERS: LibraryFilters = {
  q: '',
  topic: '',
  teacher: 'all',
  pedagogicalRole: 'all',
};

function formatMsClock(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSec / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;
  if (hours > 0) {
    return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }
  return `${mins}:${String(secs).padStart(2, '0')}`;
}

function formatDurationLabel(durationMs: number): string {
  const totalSec = Math.max(0, Math.round(durationMs / 1000));
  if (totalSec >= 60) {
    const mins = Math.floor(totalSec / 60);
    const remSec = totalSec % 60;
    return remSec > 0 ? `${mins}m ${remSec}s` : `${mins}m`;
  }
  return `${totalSec}s`;
}

function extractVideoId(url: string): string | undefined {
  try {
    const parsed = new URL(url);
    const v = parsed.searchParams.get('v');
    if (v) return v;
    const segment = parsed.pathname.split('/').filter(Boolean).pop();
    return segment || undefined;
  } catch {
    return undefined;
  }
}

function libraryItemToDiscourseCitation(
  item: TeachingsLibraryItem,
  index: number,
): DiscourseCitation {
  const startSeconds = item.start_ms != null ? item.start_ms / 1000 : undefined;
  const endSeconds = item.end_ms != null ? item.end_ms / 1000 : undefined;
  return {
    index,
    url: item.source_url,
    title: item.title || undefined,
    speaker: item.teacher,
    speakerVerified: item.speaker_verified,
    startTimestamp: startSeconds,
    endTimestamp: endSeconds,
    playbackStartSeconds: startSeconds,
    playbackEndSeconds: endSeconds,
    quote: item.excerpt,
    pointId: item.evidence_id,
    sourceSpanId: item.evidence_id,
    videoId: extractVideoId(item.source_url),
  };
}

export default function TeacherWords() {
  const [mode, setMode] = useState<TeacherWordsMode>('ask');
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<FirstPersonResponse | null>(null);
  const [errorState, setErrorState] = useState<ErrorState | null>(null);
  const [secondsRemaining, setSecondsRemaining] = useState(0);
  const [openCitation, setOpenCitation] = useState<DiscourseCitation | null>(null);

  // Browse Clip Library state
  const [libQuery, setLibQuery] = useState('');
  const [libTopic, setLibTopic] = useState('');
  const [libTeacher, setLibTeacher] = useState<string>('all');
  const [libRole, setLibRole] = useState<string>('all');
  const [libLoading, setLibLoading] = useState(false);
  const [libData, setLibData] = useState<TeachingsLibraryResponse | null>(null);
  const [knownTeachers, setKnownTeachers] = useState<string[]>([]);
  const [libError, setLibError] = useState<ErrorState | null>(null);
  const [libSecondsRemaining, setLibSecondsRemaining] = useState(0);

  const abortRef = useRef<AbortController | null>(null);
  const requestIdRef = useRef(0);
  const lastQueryRef = useRef('');
  const resultsHeadingRef = useRef<HTMLHeadingElement>(null);

  const libraryAbortRef = useRef<AbortController | null>(null);
  const libraryRequestIdRef = useRef(0);
  const libraryDebounceRef = useRef<number | null>(null);
  const lastLibraryFiltersRef = useRef<LibraryFilters>(INITIAL_LIBRARY_FILTERS);
  const prevLibraryEffectRef = useRef<{
    mode: TeacherWordsMode;
    q: string;
    topic: string;
    teacher: string;
    role: string;
  }>({ mode: 'ask', q: '', topic: '', teacher: 'all', role: 'all' });

  const askTabRef = useRef<HTMLButtonElement>(null);
  const libraryTabRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      libraryAbortRef.current?.abort();
      if (libraryDebounceRef.current !== null) {
        window.clearTimeout(libraryDebounceRef.current);
      }
    };
  }, []);

  // Countdown for rate_limited retries — ticks every second until the
  // server-given wait has elapsed, then re-enables Retry.
  useEffect(() => {
    if (errorState?.code !== 'rate_limited' || !errorState.retryAfterSeconds) {
      setSecondsRemaining(0);
      return;
    }
    setSecondsRemaining(errorState.retryAfterSeconds);
    const interval = setInterval(() => {
      setSecondsRemaining((s) => (s <= 1 ? 0 : s - 1));
    }, 1000);
    return () => clearInterval(interval);
  }, [errorState]);

  useEffect(() => {
    if (libError?.code !== 'rate_limited' || !libError.retryAfterSeconds) {
      setLibSecondsRemaining(0);
      return;
    }
    setLibSecondsRemaining(libError.retryAfterSeconds);
    const interval = setInterval(() => {
      setLibSecondsRemaining((s) => (s <= 1 ? 0 : s - 1));
    }, 1000);
    return () => clearInterval(interval);
  }, [libError]);

  // Move focus to the results heading once a response lands, so screen
  // reader / keyboard users land on the new content instead of the form.
  useEffect(() => {
    if (!loading && result) {
      resultsHeadingRef.current?.focus();
    }
  }, [loading, result]);

  const runQuery = async (text: string) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const requestId = ++requestIdRef.current;

    lastQueryRef.current = text;
    setLoading(true);
    setErrorState(null);
    setResult(null);

    try {
      const response = await queryFirstPerson(text, { signal: controller.signal });
      if (requestIdRef.current !== requestId) return; // a newer request supersedes this one
      setResult(response);
    } catch (err) {
      if (requestIdRef.current !== requestId) return;
      if (err instanceof DOMException && err.name === 'AbortError') return; // intentionally superseded
      if (err instanceof FirstPersonError) {
        setErrorState({
          code: err.code,
          message: ERROR_MESSAGES[err.code] ?? err.message,
          retryAfterSeconds: err.retryAfterSeconds,
        });
      } else {
        setErrorState({ code: 'unavailable', message: 'Something unexpected happened. Please try again.' });
      }
    } finally {
      if (requestIdRef.current === requestId) setLoading(false);
    }
  };

  const loadLibrary = useCallback(async (filters: LibraryFilters) => {
    if (libraryDebounceRef.current !== null) {
      window.clearTimeout(libraryDebounceRef.current);
      libraryDebounceRef.current = null;
    }
    libraryAbortRef.current?.abort();
    const controller = new AbortController();
    libraryAbortRef.current = controller;
    const requestId = ++libraryRequestIdRef.current;

    lastLibraryFiltersRef.current = filters;
    setLibLoading(true);
    setLibError(null);

    try {
      const response = await fetchTeachingsLibrary({
        q: filters.q.trim() || undefined,
        topic: filters.topic.trim() || undefined,
        teacher: filters.teacher !== 'all' ? filters.teacher : undefined,
        pedagogicalRole: filters.pedagogicalRole !== 'all' ? filters.pedagogicalRole : undefined,
        limit: DEFAULT_LIBRARY_LIMIT,
        signal: controller.signal,
      });
      if (libraryRequestIdRef.current !== requestId) return;
      setLibData(response);
      setKnownTeachers((prev) => {
        const next = new Set(prev);
        for (const entry of response.available_teachers ?? []) {
          const label = entry.label.trim();
          if (label) next.add(label);
        }
        for (const item of response.items) {
          if (item.speaker_verified === true && item.teacher.trim()) {
            next.add(item.teacher.trim());
          }
        }
        return Array.from(next);
      });
    } catch (err) {
      if (libraryRequestIdRef.current !== requestId) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      if (err instanceof FirstPersonError) {
        setLibError({
          code: err.code,
          message: ERROR_MESSAGES[err.code] ?? err.message,
          retryAfterSeconds: err.retryAfterSeconds,
        });
      } else {
        setLibError({ code: 'unavailable', message: 'Something unexpected happened. Please try again.' });
      }
    } finally {
      if (libraryRequestIdRef.current === requestId) setLibLoading(false);
    }
  }, []);

  useEffect(() => {
    if (mode !== 'library') {
      libraryAbortRef.current?.abort();
      if (libraryDebounceRef.current !== null) {
        window.clearTimeout(libraryDebounceRef.current);
        libraryDebounceRef.current = null;
      }
      prevLibraryEffectRef.current = {
        mode,
        q: libQuery,
        topic: libTopic,
        teacher: libTeacher,
        role: libRole,
      };
      return;
    }

    const prev = prevLibraryEffectRef.current;
    const textOnlyChanged =
      prev.mode === 'library' &&
      prev.teacher === libTeacher &&
      prev.role === libRole &&
      (prev.q !== libQuery || prev.topic !== libTopic);

    prevLibraryEffectRef.current = {
      mode,
      q: libQuery,
      topic: libTopic,
      teacher: libTeacher,
      role: libRole,
    };

    const nextFilters: LibraryFilters = {
      q: libQuery,
      topic: libTopic,
      teacher: libTeacher,
      pedagogicalRole: libRole,
    };

    if (textOnlyChanged) {
      if (libraryDebounceRef.current !== null) {
        window.clearTimeout(libraryDebounceRef.current);
      }
      libraryDebounceRef.current = window.setTimeout(() => {
        libraryDebounceRef.current = null;
        void loadLibrary(nextFilters);
      }, 180);
      return () => {
        if (libraryDebounceRef.current !== null) {
          window.clearTimeout(libraryDebounceRef.current);
          libraryDebounceRef.current = null;
        }
      };
    }

    void loadLibrary(nextFilters);
  }, [mode, libQuery, libTopic, libTeacher, libRole, loadLibrary]);

  const handleSubmit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const trimmed = query.trim();
    if (!trimmed || trimmed.length > MAX_QUERY_LENGTH) return;
    // Deliberately not gated on `loading`: submitting again while a request is
    // still in flight (e.g. the seeker edits and re-asks) aborts the stale
    // one via runQuery's AbortController + request-id guard, rather than
    // being blocked outright.
    void runQuery(trimmed);
  };

  const handleLibraryFilterSubmit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    void loadLibrary({
      q: libQuery,
      topic: libTopic,
      teacher: libTeacher,
      pedagogicalRole: libRole,
    });
  };

  const handleClearLibraryFilters = () => {
    setLibQuery('');
    setLibTopic('');
    setLibTeacher('all');
    setLibRole('all');
    prevLibraryEffectRef.current = {
      mode,
      q: '',
      topic: '',
      teacher: 'all',
      role: 'all',
    };
    void loadLibrary(INITIAL_LIBRARY_FILTERS);
  };

  const handleTabKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft' || e.key === 'Home' || e.key === 'End') {
      e.preventDefault();
      const nextMode: TeacherWordsMode =
        e.key === 'Home'
          ? 'ask'
          : e.key === 'End'
            ? 'library'
            : mode === 'ask'
              ? 'library'
              : 'ask';
      setMode(nextMode);
      (nextMode === 'ask' ? askTabRef : libraryTabRef).current?.focus();
    }
  };

  const retryDisabled = loading || (errorState?.code === 'rate_limited' && secondsRemaining > 0);
  const libRetryDisabled =
    libLoading || (libError?.code === 'rate_limited' && libSecondsRemaining > 0);
  const hasActiveLibraryFilters =
    Boolean(libQuery.trim()) ||
    Boolean(libTopic.trim()) ||
    libTeacher !== 'all' ||
    libRole !== 'all';

  return (
    <PublicShell>
      <div className="mx-auto max-w-3xl px-4 py-10 sm:py-16">
        <h1 className="font-serif text-2xl font-semibold text-foreground sm:text-3xl">
          In the Teacher&apos;s Own Words
        </h1>
        <p className="mt-2 text-sm text-muted-foreground">
          Ask a question and hear Sri Preethaji or Sri Krishnaji&apos;s exact recorded words, at
          the exact moment they were spoken — never a paraphrase, never AI-written text presented
          as theirs.
        </p>

        <div
          role="tablist"
          aria-label="View mode"
          className="mt-6 inline-flex w-full sm:w-auto rounded-lg border border-border/60 bg-muted/60 p-1"
        >
          <button
            ref={askTabRef}
            id="teacher-words-tab-ask"
            type="button"
            role="tab"
            aria-selected={mode === 'ask'}
            aria-controls="teacher-words-panel-ask"
            tabIndex={mode === 'ask' ? 0 : -1}
            onClick={() => setMode('ask')}
            onKeyDown={handleTabKeyDown}
            className={`flex-1 sm:flex-initial rounded-md px-4 py-2 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
              mode === 'ask'
                ? 'bg-background text-foreground shadow-sm'
                : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            Ask a Question
          </button>
          <button
            ref={libraryTabRef}
            id="teacher-words-tab-library"
            type="button"
            role="tab"
            aria-selected={mode === 'library'}
            aria-controls="teacher-words-panel-library"
            tabIndex={mode === 'library' ? 0 : -1}
            onClick={() => setMode('library')}
            onKeyDown={handleTabKeyDown}
            className={`flex-1 sm:flex-initial rounded-md px-4 py-2 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
              mode === 'library'
                ? 'bg-background text-foreground shadow-sm'
                : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            Browse Clip Library
          </button>
        </div>

        {mode === 'ask' && (
          <div
            id="teacher-words-panel-ask"
            role="tabpanel"
            aria-labelledby="teacher-words-tab-ask"
          >
            <form onSubmit={handleSubmit} className="mt-6 space-y-3">
              <Label htmlFor="teacher-words-query">Your question</Label>
              <Textarea
                id="teacher-words-query"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="e.g. What is the Beautiful State?"
                rows={3}
                maxLength={MAX_QUERY_LENGTH}
              />
              <Button type="submit" disabled={!query.trim()}>
                {loading ? 'Searching…' : 'Ask'}
              </Button>
            </form>

            <div className="mt-8" aria-live="polite">
              {loading && <BrandedSpinner />}

              {!loading && errorState && (
                <Alert variant="destructive">
                  <AlertDescription>
                    {errorState.code === 'rate_limited' && secondsRemaining > 0
                      ? `${errorState.message} You can retry in ${secondsRemaining}s.`
                      : errorState.message}
                  </AlertDescription>
                  {errorState.code !== 'disabled' && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="mt-3"
                      disabled={retryDisabled}
                      onClick={() => void runQuery(lastQueryRef.current)}
                    >
                      Retry
                    </Button>
                  )}
                </Alert>
              )}

              {!loading && result && (
                <TeacherWordsResult
                  result={result}
                  queryText={lastQueryRef.current}
                  onPlay={setOpenCitation}
                  headingRef={resultsHeadingRef}
                />
              )}
            </div>
          </div>
        )}

        {mode === 'library' && (
          <div
            id="teacher-words-panel-library"
            role="tabpanel"
            aria-labelledby="teacher-words-tab-library"
            className="mt-6 space-y-6"
          >
            <form
              onSubmit={handleLibraryFilterSubmit}
              className="rounded-xl border border-border/60 bg-card/60 p-4 space-y-4"
            >
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="library-filter-q">Search keyword</Label>
                  <Input
                    id="library-filter-q"
                    value={libQuery}
                    onChange={(e) => setLibQuery(e.target.value)}
                    placeholder="e.g. beautiful state, quiet clarity"
                    maxLength={200}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="library-filter-topic">Topic</Label>
                  <Input
                    id="library-filter-topic"
                    value={libTopic}
                    onChange={(e) => setLibTopic(e.target.value)}
                    placeholder="e.g. consciousness, compassion"
                    maxLength={120}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="library-filter-teacher">Teacher</Label>
                  <select
                    id="library-filter-teacher"
                    value={libTeacher}
                    onChange={(e) => setLibTeacher(e.target.value)}
                    className="flex h-10 w-full rounded-md border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                  >
                    {[{ value: 'all', label: 'All teachers' }, ...knownTeachers.map((label) => ({ value: label, label }))].map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="library-filter-role">Pedagogical role</Label>
                  <select
                    id="library-filter-role"
                    value={libRole}
                    onChange={(e) => setLibRole(e.target.value)}
                    className="flex h-10 w-full rounded-md border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                  >
                    {ROLE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Button type="submit" size="sm">
                  <Search className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                  Search clips
                </Button>
                {hasActiveLibraryFilters && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={handleClearLibraryFilters}
                  >
                    Clear filters
                  </Button>
                )}
              </div>
            </form>

            <div aria-live="polite" className="space-y-4">
              {libLoading && <BrandedSpinner />}

              {!libLoading && libError && (
                <Alert variant="destructive">
                  <AlertDescription>
                    {libError.code === 'rate_limited' && libSecondsRemaining > 0
                      ? `${libError.message} You can retry in ${libSecondsRemaining}s.`
                      : libError.message}
                  </AlertDescription>
                  {libError.code !== 'disabled' && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="mt-3"
                      disabled={libRetryDisabled}
                      onClick={() => void loadLibrary(lastLibraryFiltersRef.current)}
                    >
                      Retry
                    </Button>
                  )}
                </Alert>
              )}

              {!libLoading && !libError && libData && !libData.available && (
                <Alert className="border-amber-500/40 bg-amber-500/10 text-foreground">
                  <AlertTriangle className="h-4 w-4 text-amber-ink" aria-hidden="true" />
                  <AlertTitle>Clip library unavailable</AlertTitle>
                  <AlertDescription className="space-y-1">
                    <p>
                      Verified teaching clips are temporarily unavailable. No fallback or
                      generated clips are shown.
                    </p>
                    {libData.degraded_reason && (
                      <p className="font-mono text-xs text-muted-foreground">
                        Reason: {libData.degraded_reason}
                      </p>
                    )}
                  </AlertDescription>
                </Alert>
              )}

              {!libLoading && !libError && libData && libData.available && libData.items.length === 0 && (
                <div className="rounded-lg border border-border/50 bg-muted/30 p-6 text-center space-y-3">
                  <p className="text-sm text-muted-foreground">
                    No verified teaching clips matched your filters.
                  </p>
                  {hasActiveLibraryFilters && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={handleClearLibraryFilters}
                    >
                      Clear filters
                    </Button>
                  )}
                </div>
              )}

              {!libLoading && !libError && libData && libData.available && libData.items.length > 0 && (
                <div className="space-y-4">
                  <p className="text-xs font-medium text-muted-foreground">
                    Showing {libData.items.length} of {libData.total} verified{' '}
                    {libData.total === 1 ? 'clip' : 'clips'}
                  </p>
                  {libData.items.map((item, idx) => (
                    <LibraryClipCard
                      key={item.evidence_id}
                      item={item}
                      onWatch={(clip) =>
                        setOpenCitation(libraryItemToDiscourseCitation(clip, idx + 1))
                      }
                    />
                  ))}
                </div>
              )}
            </div>
          </div>
        )}
      </div>

      <DiscourseVideoModal
        isOpen={openCitation !== null}
        onClose={() => setOpenCitation(null)}
        citation={openCitation}
      />
    </PublicShell>
  );
}

function LibraryClipCard({
  item,
  onWatch,
}: {
  item: TeachingsLibraryItem;
  onWatch: (item: TeachingsLibraryItem) => void;
}) {
  const isVerified = item.speaker_verified === true;
  const attributionLabel = isVerified
    ? item.teacher
    : resolveAttributionLabel({
        speaker: item.teacher,
        speakerVerified: false,
        source: item.title,
      }) || 'unverified clip';

  const hasWindow = item.start_ms != null && item.end_ms != null;
  const windowText = hasWindow
    ? `${formatMsClock(item.start_ms!)} – ${formatMsClock(item.end_ms!)}`
    : item.start_ms != null
      ? `at ${formatMsClock(item.start_ms)}`
      : null;
  const durationText = item.duration_ms != null ? formatDurationLabel(item.duration_ms) : null;

  return (
    <Card data-testid="library-clip-card" className="p-4 sm:p-5 space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold text-foreground">{attributionLabel}</span>
        {isVerified ? (
          <Badge
            variant="outline"
            className="border-ojas/30 bg-ojas/10 text-ojas-ink dark:text-ojas"
          >
            <CheckCircle2 className="mr-1 h-3 w-3" aria-hidden="true" />
            Verified speaker
          </Badge>
        ) : (
          <Badge variant="outline" className="border-amber-500/40 bg-amber-500/10 text-amber-ink">
            <AlertTriangle className="mr-1 h-3 w-3" aria-hidden="true" />
            Unverified speaker
          </Badge>
        )}
        <Badge variant="secondary" className="capitalize">
          {item.pedagogical_role}
        </Badge>
        {(windowText || durationText) && (
          <span className="sm:ml-auto inline-flex items-center gap-1 text-xs text-muted-foreground tabular-nums">
            <Clock className="h-3 w-3" aria-hidden="true" />
            {windowText}
            {durationText ? ` (${durationText})` : ''}
          </span>
        )}
      </div>

      {item.title && (
        <h3 className="font-serif text-base font-medium text-foreground">{item.title}</h3>
      )}

      <blockquote className="border-l-2 border-saffron-gold/40 pl-3 font-serif text-base leading-relaxed text-foreground">
        &quot;{item.excerpt}&quot;
      </blockquote>

      <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
        <div className="flex flex-wrap gap-1.5">
          {item.concepts.map((concept) => (
            <Badge key={concept} variant="outline" className="text-xs font-normal">
              {concept}
            </Badge>
          ))}
        </div>

        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => onWatch(item)}
          aria-label={`Watch clip: ${attributionLabel}${item.title ? ` — ${item.title}` : ''}`}
        >
          <Play className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
          Watch clip
        </Button>
      </div>
    </Card>
  );
}

function TeacherWordsResult({
  result,
  queryText,
  onPlay,
  headingRef,
}: {
  result: FirstPersonResponse;
  queryText: string;
  onPlay: (citation: DiscourseCitation) => void;
  headingRef: React.RefObject<HTMLHeadingElement>;
}) {
  if (result.status === 'crisis_redirect') {
    return (
      <div
        ref={headingRef as unknown as React.RefObject<HTMLDivElement>}
        tabIndex={-1}
        role="alert"
        aria-live="assertive"
        className="whitespace-pre-wrap rounded-xl border-2 border-destructive bg-destructive/10 p-5 text-base font-medium text-foreground focus:outline-none"
      >
        <div className="mb-2 flex items-center gap-2 font-semibold text-destructive-ink">
          <Phone className="h-5 w-5" aria-hidden="true" />
          Please reach out for support
        </div>
        {result.answer_text}
      </div>
    );
  }

  if (result.status === 'abstained') {
    return (
      <p
        ref={headingRef as unknown as React.RefObject<HTMLParagraphElement>}
        tabIndex={-1}
        className="rounded-lg border border-border/50 bg-muted/30 p-4 text-sm text-muted-foreground focus:outline-none"
      >
        {result.answer_text}
      </p>
    );
  }

  if (result.status === 'error') {
    return (
      <p
        ref={headingRef as unknown as React.RefObject<HTMLParagraphElement>}
        tabIndex={-1}
        role="alert"
        className="rounded-lg border border-destructive/30 bg-destructive/5 p-4 text-sm text-destructive-ink focus:outline-none"
      >
        {result.error || 'Something went wrong retrieving these teachings.'}
      </p>
    );
  }

  // success | weak_match
  return (
    <div className="space-y-4">
      <h2
        ref={headingRef}
        tabIndex={-1}
        className="font-serif text-lg font-semibold text-foreground focus:outline-none"
      >
        Teachings found
      </h2>
      {!result.is_direct_answer && (
        <Badge variant="outline" className="border-amber-500/50 text-amber-ink">
          {result.related_clips_heading || RELATED_NOT_DIRECT_LABEL}
        </Badge>
      )}
      {result.citations.map((citation, i) => (
        <ClipCard
          key={`${citation.video_id}-${citation.start_ms}`}
          citation={citation}
          index={i + 1}
          onPlay={onPlay}
          queryText={queryText}
          isDirectAnswer={result.is_direct_answer}
          latencyMs={result.latency_ms}
          cached={result.cached}
        />
      ))}
    </div>
  );
}

function ClipCard({
  citation,
  index,
  onPlay,
  queryText,
  isDirectAnswer,
  latencyMs,
  cached,
}: {
  citation: FirstPersonCitation;
  index: number;
  onPlay: (citation: DiscourseCitation) => void;
  queryText: string;
  isDirectAnswer: boolean;
  latencyMs: number;
  cached: boolean;
}) {
  // Normalize the first-person wire shape onto the chat Citation shape so the
  // served teaching renders through the shared artifact card (verbatim quote,
  // resolved attribution, playback link) instead of a one-off blockquote.
  const [normalized] = normalizeCitations([{ ...citation }]);
  // normalizeCitations defaults a missing clip start to the answer timestamp;
  // the "(from …)" window is only honest when the payload pins an explicit one.
  const cardCitation =
    normalized && citation.playback_start_seconds == null
      ? { ...normalized, playbackStartSeconds: undefined }
      : normalized;

  return (
    <Card className="p-4">
      {cardCitation ? (
        <GuruTeachingCard
          citation={cardCitation}
          verified={citation.speaker_verified === true
            && citation.is_verbatim === true
            && citation.rights_cleared === true}
          related={!isDirectAnswer}
          index={index}
          onPlay={onPlay}
        />
      ) : (
        <blockquote
          lang={quoteLang(citation.quote_language)}
          className="border-l-2 border-saffron-gold/40 pl-3 font-serif text-base italic text-foreground"
        >
          &quot;{citation.verbatim_text}&quot;
        </blockquote>
      )}
      {/* Reuses the generic feedback loop (submitFeedbackToBackend + incognito
          guard inside EngagementCard) — no new transport. Rendered in the
          success branch only; crisis_redirect returns earlier with no card. */}
      <EngagementCard
        messageId={`fp:${citation.transcript_hash}:${citation.start_ms}`}
        messageContent={citation.verbatim_text}
        queryText={queryText}
        qualityMetadata={{
          surface: 'first_person',
          video_id: citation.video_id,
          start_ms: citation.start_ms,
          point_id: citation.point_id ?? null,
          transcript_hash: citation.transcript_hash,
          speaker: citation.speaker,
          confidence: citation.confidence,
          is_direct_answer: isDirectAnswer,
          latency_ms: latencyMs,
          cached,
        }}
      />
    </Card>
  );
}
