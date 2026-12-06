import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { PublicShell } from '@/components/layout/PublicShell';
import { supabase } from '@/integrations/supabase/client';
import { BACKEND_URL } from '@/lib/backendUrl';

type Step = { evidence_id: string; source_title: string; source_url: string; prerequisites: { evidence_id: string; explanation: string }[] };
type Path = { path_id: string; title: string; steps: Step[] };
type State = 'loading' | 'ready' | 'signin' | 'error' | 'withdrawn';
type ProgressState = 'loading' | 'loaded' | 'consent' | 'unavailable';

function safeLink(value: string): string | null {
  try { const u = new URL(value); return u.protocol === 'https:' && !u.username && !u.password ? u.href : null; }
  catch { return null; }
}

function isPath(value: unknown): value is Path {
  if (!value || typeof value !== 'object') return false;
  const path = value as Path;
  return typeof path.path_id === 'string' && typeof path.title === 'string' && Array.isArray(path.steps)
    && path.steps.every((step) => step && typeof step.evidence_id === 'string'
      && typeof step.source_title === 'string' && typeof step.source_url === 'string'
      && Array.isArray(step.prerequisites) && step.prerequisites.every((item) => item
        && typeof item.evidence_id === 'string' && typeof item.explanation === 'string'));
}

export default function LearningPaths() {
  const { t } = useTranslation();
  const [state, setState] = useState<State>('loading');
  const [paths, setPaths] = useState<Path[]>([]);
  const [selected, setSelected] = useState<Path | null>(null);
  const [offset, setOffset] = useState(0);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [completed, setCompleted] = useState<Set<string>>(new Set());
  const [progressState, setProgressState] = useState<ProgressState>('loading');
  const [progressMessage, setProgressMessage] = useState('');
  const [updatingEvidence, setUpdatingEvidence] = useState<string | null>(null);
  const request = useRef(0);

  const load = useCallback(async (id?: string, nextOffset = 0) => {
    const current = ++request.current;
    setState('loading');
    setSelected(null);
    setCompleted(new Set());
    setProgressState('loading');
    setProgressMessage('');
    setUpdatingEvidence(null);
    try {
      const { data: { session } } = await supabase.auth.getSession();
      if (current !== request.current) return;
      if (!session?.access_token) { setPaths([]); setState('signin'); return; }
      const endpoint = id ? `/${encodeURIComponent(id)}` : `?offset=${nextOffset}&limit=20`;
      const response = await fetch(`${BACKEND_URL}/api/learning-paths${endpoint}`, {
        headers: { Authorization: `Bearer ${session.access_token}` }, cache: 'no-store',
      });
      if (current !== request.current) return;
      if (response.status === 401 || response.status === 403) { setPaths([]); setState('signin'); return; }
      if (id && response.status === 404) { setState('withdrawn'); return; }
      if (!response.ok) throw new Error('unavailable');
      const result = await response.json();
      if (current !== request.current) return;
      if (id) {
        if (!isPath(result) || result.path_id !== id) throw new Error('invalid');
        setSelected(result);
        try {
          const progressResponse = await fetch(`${BACKEND_URL}/api/learning-paths/${encodeURIComponent(id)}/progress`, {
            headers: { Authorization: `Bearer ${session.access_token}` }, cache: 'no-store',
          });
          if (current !== request.current) return;
          if (progressResponse.status === 404) {
            setSelected(null);
            setCompleted(new Set());
            setProgressState('unavailable');
            setProgressMessage('');
            setState('withdrawn');
            return;
          } else if (progressResponse.status === 403) {
            setProgressState('consent');
            setProgressMessage(t('learningPaths.progressConsent', 'Turn on memory consent to save learning progress.'));
          } else if (!progressResponse.ok) {
            setProgressState('unavailable');
            setProgressMessage(t('learningPaths.progressUnavailable', 'Learning progress is temporarily unavailable.'));
          } else {
            const progress: unknown = await progressResponse.json();
            if (current !== request.current) return;
            if (!progress || typeof progress !== 'object' || !Array.isArray((progress as { completed_evidence_ids?: unknown }).completed_evidence_ids)
              || !(progress as { completed_evidence_ids: unknown[] }).completed_evidence_ids.every((value) => typeof value === 'string')) throw new Error('invalid progress');
            setCompleted(new Set((progress as { completed_evidence_ids: string[] }).completed_evidence_ids));
            setProgressState('loaded');
          }
        } catch {
          if (current !== request.current) return;
          setProgressState('unavailable');
          setProgressMessage(t('learningPaths.progressUnavailable', 'Learning progress is temporarily unavailable.'));
        }
      }
      else {
        if (!Array.isArray(result.paths) || !result.paths.every(isPath)
          || (result.next_offset !== null && (!Number.isInteger(result.next_offset) || result.next_offset <= nextOffset))) throw new Error('invalid');
        setPaths(result.paths);
        setOffset(nextOffset);
        setNextOffset(result.next_offset);
      }
      setState('ready');
    } catch { if (current === request.current) setState('error'); }
  }, [t]);

  useEffect(() => {
    void load();
    const { data: { subscription } } = supabase.auth.onAuthStateChange((event) => {
      if (event === 'INITIAL_SESSION') return;
      request.current += 1;
      setPaths([]);
      setSelected(null);
      if (event === 'SIGNED_OUT') setState('signin');
      else void load();
    });
    return () => { request.current += 1; subscription.unsubscribe(); };
  }, [load]);

  async function setStepCompleted(evidenceId: string, value: boolean) {
    if (!selected || progressState !== 'loaded' || updatingEvidence) return;
    const current = request.current;
    setUpdatingEvidence(evidenceId);
    setProgressMessage('');
    try {
      const { data: { session } } = await supabase.auth.getSession();
      if (current !== request.current || !session?.access_token) return;
      const response = await fetch(`${BACKEND_URL}/api/learning-paths/${encodeURIComponent(selected.path_id)}/progress`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${session.access_token}`, 'Content-Type': 'application/json' },
        cache: 'no-store',
        body: JSON.stringify({ evidence_id: evidenceId, completed: value }),
      });
      if (current !== request.current) return;
      if (response.status === 403) {
        setProgressState('consent');
        setCompleted(new Set());
        setProgressMessage(t('learningPaths.progressConsent', 'Turn on memory consent to save learning progress.'));
        return;
      }
      if (response.status === 404) { void load(selected.path_id); return; }
      if (!response.ok) throw new Error('progress save failed');
      setCompleted((previous) => {
        const next = new Set(previous);
        if (value) next.add(evidenceId); else next.delete(evidenceId);
        return next;
      });
    } catch {
      if (current === request.current) setProgressMessage(t('learningPaths.progressSaveError', 'Progress could not be saved. Please try again.'));
    } finally {
      if (current === request.current) setUpdatingEvidence(null);
    }
  }

  return <PublicShell><div className="mx-auto max-w-4xl px-4 py-10 sm:py-16">
    <Link to="/profile?tab=journey" className="text-sm text-ojas-ink underline">{t('learningPaths.back', 'Back to your journey')}</Link>
    <header className="mt-7 max-w-2xl"><p className="text-sm font-semibold uppercase tracking-widest text-ojas-ink">{t('learningPaths.eyebrow', 'Learn at your own pace')}</p>
      <h1 className="mt-3 font-display text-4xl sm:text-5xl text-foreground">{t('learningPaths.title', 'Guided learning paths')}</h1>
      <p className="mt-4 text-muted-foreground leading-relaxed">{t('learningPaths.intro', 'Explore reviewed teachings in a thoughtful sequence, with sources and the reasons for each prerequisite.')}</p></header>
    <div className="mt-9" aria-live="polite">
      {state === 'loading' && <p role="status">{t('learningPaths.loading', 'Loading learning paths…')}</p>}
      {state === 'signin' && <div role="status"><p>{t('learningPaths.signInPrompt', 'Sign in to explore learning paths.')}</p><Link className="mt-3 inline-block underline text-ojas-ink" to="/auth">{t('learningPaths.signIn', 'Sign in')}</Link></div>}
      {state === 'error' && <div role="alert"><p>{t('learningPaths.error', 'Learning paths are unavailable right now.')}</p><button className="mt-3 underline text-ojas-ink" onClick={() => void load()}>{t('learningPaths.retry', 'Try again')}</button></div>}
      {state === 'withdrawn' && <div role="status"><p>{t('learningPaths.withdrawn', 'This path is no longer available. Its sources may have changed.')}</p><button className="mt-3 underline text-ojas-ink" onClick={() => void load()}>{t('learningPaths.seePaths', 'See available paths')}</button></div>}
      {state === 'ready' && selected && <section><button className="underline text-ojas-ink" onClick={() => void load(undefined, offset)}>{t('learningPaths.allPaths', 'All paths')}</button>
        <h2 className="mt-6 font-display text-3xl">{selected.title}</h2>{progressState === 'loaded' && <p className="mt-2 text-sm text-muted-foreground">{t('learningPaths.progressSummary', '{{completed}} of {{total}} teachings complete', { completed: completed.size, total: selected.steps.length })}</p>}<ol className="mt-6 space-y-4">
          {selected.steps.map((step, i) => <li key={step.evidence_id} className="rounded-2xl border border-border bg-card p-5">
            <p className="text-sm text-muted-foreground">{t('learningPaths.teachingNumber', 'Teaching {{number}}', { number: i + 1 })}</p>
            <h3 className="mt-1 text-lg font-semibold break-words">{step.source_title || 'Source teaching'}</h3>
            {safeLink(step.source_url) ? <a className="mt-3 inline-block text-ojas-ink underline break-all" href={safeLink(step.source_url)!} target="_blank" rel="noopener noreferrer">Open source teaching <span className="sr-only">{t('learningPaths.newTab', '(opens in a new tab)')}</span></a> : <p className="mt-3 text-muted-foreground">{t('learningPaths.sourceUnavailable', 'Source link unavailable.')}</p>}
            <button className="mt-4 rounded-lg border border-border px-3 py-2 text-sm focus-visible:ring-2 focus-visible:ring-ojas disabled:opacity-60" disabled={progressState !== 'loaded' || updatingEvidence !== null} aria-pressed={completed.has(step.evidence_id)} onClick={() => void setStepCompleted(step.evidence_id, !completed.has(step.evidence_id))}>{updatingEvidence === step.evidence_id ? t('learningPaths.progressSaving', 'Saving…') : completed.has(step.evidence_id) ? t('learningPaths.progressCompleted', 'Completed · mark as not complete') : t('learningPaths.progressComplete', 'Mark teaching complete')}</button>
            {step.prerequisites.length > 0 && <div className="mt-4 border-t border-border pt-3"><p className="text-sm font-semibold">{t('learningPaths.whyNext', 'Why this comes next')}</p><ul className="mt-1 list-disc pl-5 text-sm text-muted-foreground">{step.prerequisites.map((p) => <li key={p.evidence_id}>{p.explanation}</li>)}</ul></div>}
          </li>)}
        </ol>{progressMessage && <div role="status" className="mt-4 text-sm text-muted-foreground"><p>{progressMessage}</p>{progressState === 'consent' && <Link className="mt-2 inline-block underline text-ojas-ink" to="/profile?tab=memory">{t('learningPaths.manageConsent', 'Manage memory consent')}</Link>}</div>}<button className="mt-6 underline text-ojas-ink" onClick={() => void load(selected.path_id)}>{t('learningPaths.refresh', 'Refresh source availability')}</button></section>}
      {state === 'ready' && !selected && <section aria-label={t('learningPaths.available', 'Available learning paths')}>
        {paths.length === 0 ? <p>{t('learningPaths.empty', 'No reviewed learning paths are available yet.')}</p> : <ul className="grid gap-4 sm:grid-cols-2">{paths.map((path) => <li key={path.path_id}><button className="w-full min-h-28 rounded-2xl border border-border bg-card p-5 text-left hover:border-ojas focus-visible:ring-2 focus-visible:ring-ojas" onClick={() => void load(path.path_id)}><span className="font-display text-xl font-semibold">{path.title}</span><span className="mt-2 block text-sm text-muted-foreground">{t('learningPaths.explore', '{{count}} teachings · Explore path →', { count: path.steps.length })}</span></button></li>)}</ul>}
        <div className="mt-6 flex gap-6">{offset > 0 && <button className="underline text-ojas-ink" onClick={() => void load(undefined, Math.max(0, offset - 20))}>{t('learningPaths.previous', 'Previous')}</button>}{nextOffset !== null && <button className="underline text-ojas-ink" onClick={() => void load(undefined, nextOffset)}>{t('learningPaths.next', 'Next')}</button>}</div></section>}
    </div>
  </div></PublicShell>;
}
