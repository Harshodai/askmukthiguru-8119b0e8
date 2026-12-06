/**
 * Structured program planning for one project: ordered sessions, each with ordered teachings
 * bound to evidence IDs.
 *
 * Why only IDs are edited here: the server stores IDs and re-resolves them on every read, so a
 * teaching whose evidence was withdrawn shows as unavailable instead of lingering as copied text.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { fetchWithAuth } from "@/admin/lib/api";

interface Teaching { evidence_id: string; status: "available" | "unavailable"; source_title?: string; text?: string }
interface ProgramSessionView { session_id: string; title: string; notes: string; teachings: Teaching[] }
interface Draft { session_id?: string; title: string; notes: string; evidence_ids: string }

const PROGRAM_VIEW_TTL_MS = 30_000;

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

function getHttpStatus(error: unknown): number | null {
  if (error && typeof error === "object" && "status" in error) {
    const status = (error as { status?: unknown }).status;
    if (typeof status === "number") return status;
  }
  if (error instanceof Error) {
    if (/session expired/i.test(error.message)) return 401;
    if (/access denied|forbidden/i.test(error.message)) return 403;
    const match = error.message.match(/\b(401|403|404|409|422)\b/);
    if (match) return Number(match[1]);
  }
  return null;
}

function formatProgramError(error: unknown, t: TFunction): { status: number | null; message: string } {
  const status = getHttpStatus(error);
  const rawMessage = error instanceof Error ? error.message : "";
  if (status === 401) {
    return {
      status,
      message: t("editorial.workspace.program.unauthorized", "Session expired. Please sign in again to access this program."),
    };
  }
  if (status === 403) {
    return {
      status,
      message: t("editorial.workspace.program.forbidden", "You do not have permission to access or save this program."),
    };
  }
  if (status === 404) {
    return {
      status,
      message: t("editorial.workspace.program.notFound", "This project or program was not found."),
    };
  }
  if (status === 409) {
    return {
      status,
      message: t("editorial.workspace.program.conflict", "The program changed elsewhere. Load the program again before saving."),
    };
  }
  if (status === 422) {
    const cleanDetail = rawMessage && !/^API error:\s*422\b/i.test(rawMessage) ? rawMessage : "";
    return {
      status,
      message: cleanDetail || t("editorial.workspace.program.validationError", "Some session details or evidence IDs are invalid or unavailable."),
    };
  }
  return {
    status,
    message: rawMessage || t("editorial.workspace.error", "The request could not be completed."),
  };
}

export function ProgramPlanPanel({ projectId, organizationId, canWrite }: { projectId: string; organizationId?: string; canWrite: boolean }) {
  const { t } = useTranslation();
  const [views, setViews] = useState<ProgramSessionView[]>([]);
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [pending, setPending] = useState(false);
  const [excerptExpiresAt, setExcerptExpiresAt] = useState<number | null>(null);
  const [idleExpiresAt, setIdleExpiresAt] = useState<number | null>(null);
  const generation = useRef(0);
  const activeController = useRef<AbortController | null>(null);
  const alertRef = useRef<HTMLParagraphElement | null>(null);
  const loadButtonRef = useRef<HTMLButtonElement | null>(null);
  const sessionsRef = useRef<HTMLDivElement | null>(null);
  const pendingFocusRecovery = useRef<"alert" | "load" | null>(null);

  const captureFocusForClear = useCallback((target: "alert" | "load") => {
    const active = typeof document !== "undefined" ? document.activeElement : null;
    if (active && sessionsRef.current?.contains(active)) {
      pendingFocusRecovery.current = target;
    }
  }, []);

  useEffect(() => {
    const target = pendingFocusRecovery.current;
    if (!target) return;
    if (target === "alert" && error && alertRef.current) {
      pendingFocusRecovery.current = null;
      alertRef.current.focus({ preventScroll: true });
    } else if (target === "load" && loadButtonRef.current) {
      pendingFocusRecovery.current = null;
      loadButtonRef.current.focus({ preventScroll: true });
    }
  }, [error, drafts, views, loaded]);

  // Switching project or organization must not leave the previous plan on screen.
  useLayoutEffect(() => {
    setViews([]);
    setDrafts([]);
    setError(null);
    setLoaded(false);
    setPending(false);
    setExcerptExpiresAt(null);
    setIdleExpiresAt(null);
    return () => {
      generation.current += 1;
      activeController.current?.abort();
      activeController.current = null;
    };
  }, [projectId, organizationId]);

  const headers = useMemo<Record<string, string>>(
    () => (organizationId ? { "X-Organization-ID": organizationId } : ({} as Record<string, string>)),
    [organizationId],
  );
  const url = `/api/editorial/projects/${encodeURIComponent(projectId)}/program`;

  useEffect(() => {
    if (excerptExpiresAt === null && idleExpiresAt === null) return;
    const expire = () => {
      const now = Date.now();
      const idleExpired = idleExpiresAt !== null && now >= idleExpiresAt;
      const excerptExpired = excerptExpiresAt !== null && now >= excerptExpiresAt;
      if (!idleExpired && !excerptExpired) return;
      if (idleExpired) {
        captureFocusForClear("alert");
        generation.current += 1;
        activeController.current?.abort();
        activeController.current = null;
        setPending(false);
        setViews([]);
        setDrafts([]);
        setLoaded(false);
        setExcerptExpiresAt(null);
        setIdleExpiresAt(null);
        setError(t("editorial.workspace.program.viewExpired", "This program plan view expired due to inactivity. Load the program again to continue."));
        return;
      }
      setViews([]);
      setExcerptExpiresAt(null);
      setError(t("editorial.workspace.program.excerptsExpired", "Displayed teaching excerpts expired. Load program again to verify current evidence access."));
    };
    const nextAt = Math.min(
      excerptExpiresAt ?? Number.POSITIVE_INFINITY,
      idleExpiresAt ?? Number.POSITIVE_INFINITY,
    );
    const timer = window.setTimeout(expire, Math.max(0, nextAt - Date.now()));
    const onResume = () => expire();
    document.addEventListener("visibilitychange", onResume);
    window.addEventListener("pageshow", onResume);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onResume);
      window.removeEventListener("pageshow", onResume);
    };
  }, [excerptExpiresAt, idleExpiresAt, captureFocusForClear, t]);

  const apply = (sessions: ProgramSessionView[]) => {
    setViews(sessions);
    setDrafts(sessions.map((s) => ({
      session_id: s.session_id,
      title: s.title,
      notes: s.notes,
      evidence_ids: s.teachings.map((x) => x.evidence_id).join(", "),
    })));
    const now = Date.now();
    const hasExcerpt = sessions.some((s) =>
      s.teachings.some((x) => x.status === "available" && typeof x.text === "string"),
    );
    setExcerptExpiresAt(hasExcerpt ? now + PROGRAM_VIEW_TTL_MS : null);
    setIdleExpiresAt(now + PROGRAM_VIEW_TTL_MS);
  };

  const call = async (init: RequestInit) => {
    if (pending || (init.method === "PUT" && (!canWrite || !loaded))) return;
    activeController.current?.abort();
    const controller = new AbortController();
    activeController.current = controller;
    const current = ++generation.current;
    setPending(true);
    if (!init.method) setLoaded(false);
    setError(null);
    setViews([]);
    setExcerptExpiresAt(null);
    try {
      const res = await fetchWithAuth<{ program: { sessions: ProgramSessionView[] } | null }>(url, {
        headers,
        ...init,
        signal: controller.signal,
      });
      if (current === generation.current && !controller.signal.aborted) {
        apply(res.program?.sessions ?? []);
        setLoaded(true);
      }
    } catch (e) {
      if (current !== generation.current || controller.signal.aborted || isAbortError(e)) return;
      const { status, message } = formatProgramError(e, t);
      if (status === 401 || status === 403 || status === 404) {
        captureFocusForClear("alert");
        setViews([]);
        setDrafts([]);
        setLoaded(false);
        setIdleExpiresAt(null);
      } else if (status === 409) {
        captureFocusForClear("alert");
        setViews([]);
        setLoaded(false);
        setIdleExpiresAt(null);
      } else if (status === 422) {
        setViews([]);
        if (loaded) setIdleExpiresAt(Date.now() + PROGRAM_VIEW_TTL_MS);
      }
      setError(message);
    } finally {
      if (activeController.current === controller) {
        activeController.current = null;
      }
      if (current === generation.current) setPending(false);
    }
  };
  const save = () => void call({
    method: "PUT",
    body: JSON.stringify({ sessions: drafts.map((d) => ({
      ...(d.session_id ? { session_id: d.session_id } : {}),
      title: d.title.trim(),
      notes: d.notes,
      evidence_ids: d.evidence_ids.split(",").map((id) => id.trim()).filter(Boolean),
    })) }),
  });
  const touchDraft = () => {
    if (loaded || drafts.length > 0) setIdleExpiresAt(Date.now() + PROGRAM_VIEW_TTL_MS);
  };
  const update = (index: number, patch: Partial<Draft>) => {
    touchDraft();
    setDrafts((cur) => cur.map((d, i) => i === index ? { ...d, ...patch } : d));
  };
  const move = (index: number) => {
    touchDraft();
    setDrafts((cur) => index === 0 ? cur : cur.map((d, i, all) => i === index ? all[index - 1] : i === index - 1 ? all[index] : d));
  };

  return <Card>
    <CardHeader>
      <CardTitle>{t("editorial.workspace.program.title", "Program plan")}</CardTitle>
      <CardDescription>{t("editorial.workspace.program.description", "Order the sessions and bind each teaching to an evidence ID. A teaching is shown only while its evidence remains available.")}</CardDescription>
    </CardHeader>
    <CardContent className="space-y-3 text-sm">
      {error && <p ref={alertRef} tabIndex={-1} role="alert" className="focus:outline-none">{error}</p>}
      <Button ref={loadButtonRef} type="button" variant="outline" disabled={pending} onClick={() => void call({})}>{t("editorial.workspace.program.load", "Load program")}</Button>
      {drafts.length === 0 && <p className="text-muted-foreground">{t("editorial.workspace.program.empty", "No program loaded.")}</p>}
      <div ref={sessionsRef} className="space-y-3">
        {drafts.map((draft, index) => <div key={draft.session_id ?? index} className="space-y-2 rounded-md border p-3">
          {canWrite
            ? <fieldset className="flex flex-wrap gap-2" disabled={!loaded || pending}>
              <Input aria-label={t("editorial.workspace.program.sessionTitle", "Session title")} value={draft.title} maxLength={200} onChange={(e) => update(index, { title: e.target.value })} />
              <Input aria-label={t("editorial.workspace.program.evidenceIds", "Evidence IDs (comma separated)")} value={draft.evidence_ids} onChange={(e) => update(index, { evidence_ids: e.target.value })} />
              <Button type="button" size="sm" variant="outline" disabled={index === 0} onClick={() => move(index)}>{t("editorial.workspace.program.moveUp", "Move up")}</Button>
              <Button type="button" size="sm" variant="outline" onClick={() => { touchDraft(); setDrafts((cur) => cur.filter((_, i) => i !== index)); }}>{t("editorial.workspace.program.remove", "Remove session")}</Button>
            </fieldset>
            : <p className="font-medium">{draft.title}</p>}
          {views.find((v) => v.session_id === draft.session_id)?.teachings.map((x) => <p key={x.evidence_id}>
            {x.status === "available" ? `${x.source_title}: ${x.text}` : t("editorial.workspace.unavailable", "Unavailable: withdrawn or no longer eligible")}
          </p>)}
        </div>)}
      </div>
      {canWrite && <div className="flex gap-2">
        <Button type="button" variant="outline" disabled={!loaded || pending} onClick={() => { touchDraft(); setDrafts((cur) => [...cur, { title: "", notes: "", evidence_ids: "" }]); }}>{t("editorial.workspace.program.addSession", "Add session")}</Button>
        <Button type="button" disabled={!loaded || pending || drafts.length === 0} onClick={save}>{t("editorial.workspace.program.save", "Save program")}</Button>
      </div>}
    </CardContent>
  </Card>;
}
