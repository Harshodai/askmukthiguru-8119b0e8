/**
 * Research collections and comparison for one editorial scope (personal or one organization).
 *
 * Why it is built this way: the server is the only source of truth. This panel never caches
 * teaching text between loads, so a source withdrawn on the server disappears the next time
 * the collection or comparison is refreshed. The organization header is the only scope
 * selector; the server re-checks membership and permission on every request.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { fetchWithAuth, fetchWithAuthResponse } from "@/admin/lib/api";

interface CollectionSummary { id: string; name: string; description: string; item_count: number }
interface CollectionItem {
  id: string;
  kind: "dossier" | "evidence";
  status: "available" | "unavailable";
  evidence_id?: string | null;
  evidence?: { source_title: string; text: string } | null;
  title?: string | null;
  topic?: string | null;
}
interface CollectionDetail extends CollectionSummary { items: CollectionItem[]; evidence_view_token?: string | null }
interface ComparisonResult {
  sets: Array<{ label: string; available: string[]; withdrawn: string[]; stale: string[]; only_here: string[] }>;
  agreement: string[];
  potential_conflicts: Array<{ set: string; evidence_a: string; evidence_b: string }>;
  evidence: Record<string, { source_title: string; text: string }>;
  evidence_view_token?: string | null;
}
interface RevalidationResponse { statuses: Array<{ evidence_id: string; status: "available" | "changed" | "unavailable" }> }
// Keep the hard retention ceiling even when lightweight server checks succeed.
const EVIDENCE_VIEW_TTL_MS = 30_000;
const EVIDENCE_REVALIDATION_INTERVAL_MS = 12_000;
const MAX_EVIDENCE_REVALIDATION_ATTEMPTS = 5;

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

export function ResearchWorkspacePanel({ organizationId, canWrite }: { organizationId?: string; canWrite: boolean }) {
  const { t } = useTranslation();
  const [collections, setCollections] = useState<CollectionSummary[]>([]);
  const [open, setOpen] = useState<CollectionDetail | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [result, setResult] = useState<ComparisonResult | null>(null);
  const [name, setName] = useState("");
  const [evidenceId, setEvidenceId] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [evidenceViewExpiresAt, setEvidenceViewExpiresAt] = useState<number | null>(null);
  const [evidenceViewToken, setEvidenceViewToken] = useState<string | null>(null);
  const activeEvidenceViewToken = useRef<string | null>(null);
  const actionController = useRef<AbortController | null>(null);
  const revalidateController = useRef<AbortController | null>(null);
  const alertRef = useRef<HTMLParagraphElement | null>(null);
  const loadButtonRef = useRef<HTMLButtonElement | null>(null);
  const evidenceViewRef = useRef<HTMLDivElement | null>(null);
  const collectionsListRef = useRef<HTMLUListElement | null>(null);
  const pendingFocusRecovery = useRef<"alert" | "load" | null>(null);
  // A response that arrives after the scope changed must be dropped, never shown under the new scope.
  const generation = useRef(0);

  const captureFocusForClear = useCallback((clearingCollections: boolean, target: "alert" | "load") => {
    const active = typeof document !== "undefined" ? document.activeElement : null;
    if (!active) return;
    const inEvidence = evidenceViewRef.current?.contains(active) ?? false;
    const inCollections = clearingCollections && (collectionsListRef.current?.contains(active) ?? false);
    if (inEvidence || inCollections) {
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
  }, [error, open, result, collections]);

  useLayoutEffect(() => {
    setCollections([]);
    setOpen(null);
    setResult(null);
    setSelected([]);
    setName("");
    setEvidenceId("");
    setError(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    return () => {
      generation.current += 1;
      actionController.current?.abort();
      actionController.current = null;
      revalidateController.current?.abort();
      revalidateController.current = null;
    };
  }, [organizationId]);
  const headers = useMemo<Record<string, string>>(
    () => (organizationId ? { "X-Organization-ID": organizationId } : ({} as Record<string, string>)),
    [organizationId],
  );
  const fail = (e: unknown) => setError(e instanceof Error ? e.message : t("editorial.workspace.error", "The request could not be completed."));

  const clearEvidenceView = useCallback((message: string) => {
    captureFocusForClear(false, "alert");
    revalidateController.current?.abort();
    revalidateController.current = null;
    activeEvidenceViewToken.current = null;
    setEvidenceViewToken(null);
    setEvidenceViewExpiresAt(null);
    setOpen(null);
    setResult(null);
    setError(message);
  }, [captureFocusForClear]);

  useEffect(() => {
    if (evidenceViewExpiresAt === null) return;
    const expire = () => {
      if (Date.now() < evidenceViewExpiresAt) return;
      captureFocusForClear(false, "alert");
      generation.current += 1;
      actionController.current?.abort();
      actionController.current = null;
      revalidateController.current?.abort();
      revalidateController.current = null;
      setOpen(null);
      setResult(null);
      setEvidenceViewExpiresAt(null);
      setEvidenceViewToken(null);
      activeEvidenceViewToken.current = null;
      setError(t("editorial.workspace.viewExpired", "This research view expired. Reopen it to check current evidence access."));
    };
    const resume = () => expire();
    const timer = window.setTimeout(expire, Math.max(0, evidenceViewExpiresAt - Date.now()));
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("pageshow", resume);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("pageshow", resume);
    };
  }, [evidenceViewExpiresAt, captureFocusForClear, t]);

  useEffect(() => {
    if (!evidenceViewToken) return;
    const ids = open
      ? open.items.filter((item) => item.kind === "evidence" && item.status === "available" && typeof item.evidence?.text === "string").map((item) => item.evidence_id)
      : result
        ? Object.entries(result.evidence).filter(([, item]) => typeof item?.text === "string").map(([id]) => id)
        : [];
    const expected = ids.filter((id): id is string => typeof id === "string");
    if (expected.length === 0) return;
    const expectedSet = new Set(expected);
    if (expectedSet.size !== expected.length) {
      clearEvidenceView(t("editorial.workspace.viewNeedsReopen", "Evidence access changed. Reopen this research view to continue."));
      return;
    }

    let stopped = false;
    let inFlight = false;
    let attempts = 0;
    const deadlineAt = evidenceViewExpiresAt ?? (Date.now() + EVIDENCE_VIEW_TTL_MS);
    const revalidate = async () => {
      if (stopped || inFlight || activeEvidenceViewToken.current !== evidenceViewToken) return;
      if (attempts >= MAX_EVIDENCE_REVALIDATION_ATTEMPTS || Date.now() >= deadlineAt) return;
      if (document.visibilityState === "hidden") return;
      inFlight = true;
      attempts += 1;
      const controller = new AbortController();
      revalidateController.current = controller;
      const timeout = window.setTimeout(() => controller.abort(), 8_000);
      try {
        const response = await fetchWithAuth<RevalidationResponse>("/api/editorial/research/views/revalidate", {
          method: "POST", headers,
          body: JSON.stringify({ view_token: evidenceViewToken }),
          signal: controller.signal,
        });
        if (stopped || controller.signal.aborted || activeEvidenceViewToken.current !== evidenceViewToken) return;
        const statuses = response?.statuses;
        if (!Array.isArray(statuses) || statuses.length !== expected.length) throw new Error("Malformed evidence status response");
        const seen = new Set<string>();
        for (const item of statuses) {
          if (!item || typeof item.evidence_id !== "string" || seen.has(item.evidence_id)
            || !expectedSet.has(item.evidence_id)
            || !["available", "changed", "unavailable"].includes(item.status)) {
            throw new Error("Malformed evidence status response");
          }
          seen.add(item.evidence_id);
          if (item.status !== "available") throw new Error("Evidence is no longer current");
        }
        if (seen.size !== expectedSet.size) throw new Error("Evidence status response is incomplete");
      } catch {
        if (!stopped && activeEvidenceViewToken.current === evidenceViewToken) {
          clearEvidenceView(t("editorial.workspace.viewNeedsReopen", "Evidence access changed. Reopen this research view to continue."));
        }
      } finally {
        window.clearTimeout(timeout);
        if (revalidateController.current === controller) revalidateController.current = null;
        inFlight = false;
      }
    };
    const onVisible = () => { if (document.visibilityState !== "hidden") void revalidate(); };
    const interval = window.setInterval(() => { void revalidate(); }, EVIDENCE_REVALIDATION_INTERVAL_MS);
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("pageshow", onVisible);
    void revalidate();
    return () => {
      stopped = true;
      window.clearInterval(interval);
      revalidateController.current?.abort();
      revalidateController.current = null;
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("pageshow", onVisible);
    };
  }, [evidenceViewToken, evidenceViewExpiresAt, open, result, headers, clearEvidenceView, t]);

  const run = async (action: (current: number, signal: AbortSignal) => Promise<void>) => {
    actionController.current?.abort();
    const controller = new AbortController();
    actionController.current = controller;
    const current = ++generation.current;
    setError(null);
    try {
      await action(current, controller.signal);
    } catch (e) {
      if (current !== generation.current || controller.signal.aborted || isAbortError(e)) return;
      // A failed request can mean current membership or evidence access was lost.
      captureFocusForClear(true, "alert");
      setCollections([]);
      setOpen(null);
      setResult(null);
      setSelected([]);
      setEvidenceViewExpiresAt(null);
      setEvidenceViewToken(null);
      activeEvidenceViewToken.current = null;
      fail(e);
    } finally {
      if (actionController.current === controller) {
        actionController.current = null;
      }
    }
  };

  const fetchCollections = async (current: number, signal: AbortSignal) => {
    captureFocusForClear(false, "load");
    setOpen(null);
    setResult(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    const res = await fetchWithAuth<{ collections: CollectionSummary[] }>("/api/editorial/collections", { headers, signal });
    if (current === generation.current && !signal.aborted) {
      setCollections(res.collections);
      setSelected((cur) => cur.filter((id) => res.collections.some((c) => c.id === id)));
    }
  };

  const fetchCollectionDetail = async (id: string, current: number, signal: AbortSignal) => {
    // Remove the previous source text while a different collection is loading.
    captureFocusForClear(false, "load");
    setOpen(null);
    setResult(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    const res = await fetchWithAuth<CollectionDetail>(`/api/editorial/collections/${encodeURIComponent(id)}`, { headers, signal });
    if (current === generation.current && !signal.aborted) {
      const visibleIds = res.items.filter((item) => item.kind === "evidence" && item.status === "available" && typeof item.evidence?.text === "string");
      if (visibleIds.length && (typeof res.evidence_view_token !== "string" || !res.evidence_view_token)) {
        clearEvidenceView(t("editorial.workspace.viewNeedsReopen", "Evidence access changed. Reopen this research view to continue."));
        return;
      }
      activeEvidenceViewToken.current = res.evidence_view_token ?? null;
      setEvidenceViewToken(res.evidence_view_token ?? null);
      setOpen(res);
      setEvidenceViewExpiresAt(Date.now() + EVIDENCE_VIEW_TTL_MS);
    }
  };

  const load = () => run((current, signal) => fetchCollections(current, signal));
  const show = (id: string) => run((current, signal) => fetchCollectionDetail(id, current, signal));
  const create = () => run(async (current, signal) => {
    await fetchWithAuth("/api/editorial/collections", { method: "POST", headers, body: JSON.stringify({ name }), signal });
    if (current !== generation.current || signal.aborted) return;
    setName("");
    await fetchCollections(current, signal);
  });
  const addEvidence = () => run(async (current, signal) => {
    if (!open) return;
    const targetId = open.id;
    await fetchWithAuth(`/api/editorial/collections/${encodeURIComponent(targetId)}/items`, {
      method: "POST", headers, body: JSON.stringify({ kind: "evidence", evidence_id: evidenceId.trim() }), signal,
    });
    if (current !== generation.current || signal.aborted) return;
    setEvidenceId("");
    await fetchCollectionDetail(targetId, current, signal);
  });
  const removeItem = (itemId: string) => run(async (current, signal) => {
    if (!open) return;
    const targetId = open.id;
    // 204 has no body, so use the raw-response helper instead of the JSON one.
    await fetchWithAuthResponse(`/api/editorial/collections/${encodeURIComponent(targetId)}/items/${encodeURIComponent(itemId)}`, { method: "DELETE", headers, signal });
    if (current !== generation.current || signal.aborted) return;
    await fetchCollectionDetail(targetId, current, signal);
  });
  const removeCollection = () => run(async (current, signal) => {
    if (!open) return;
    captureFocusForClear(false, "load");
    await fetchWithAuthResponse(`/api/editorial/collections/${encodeURIComponent(open.id)}`, { method: "DELETE", headers, signal });
    if (current !== generation.current || signal.aborted) return;
    setOpen(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    await fetchCollections(current, signal);
  });
  const compare = () => run(async (current, signal) => {
    // Drop cached excerpts while the server rechecks source eligibility.
    captureFocusForClear(false, "load");
    setOpen(null);
    setResult(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    const sets = collections.filter((c) => selected.includes(c.id)).map((c) => ({ label: c.name, collection_id: c.id }));
    if (sets.length < 2) return;
    const res = await fetchWithAuth<ComparisonResult>("/api/editorial/comparisons", { method: "POST", headers, body: JSON.stringify({ sets }), signal });
    if (current === generation.current && !signal.aborted) {
      const visibleIds = Object.values(res.evidence).filter((item) => typeof item?.text === "string");
      if (visibleIds.length && (typeof res.evidence_view_token !== "string" || !res.evidence_view_token)) {
        clearEvidenceView(t("editorial.workspace.viewNeedsReopen", "Evidence access changed. Reopen this research view to continue."));
        return;
      }
      activeEvidenceViewToken.current = res.evidence_view_token ?? null;
      setEvidenceViewToken(res.evidence_view_token ?? null);
      setResult(res);
      setEvidenceViewExpiresAt(Date.now() + EVIDENCE_VIEW_TTL_MS);
    }
  });

  return <Card>
    <CardHeader>
      <CardTitle>{t("editorial.workspace.title", "Research collections")}</CardTitle>
      <CardDescription>{t("editorial.workspace.description", "Group saved dossiers or evidence IDs and compare them. Evidence is re-checked on every view, and withdrawn sources disappear.")}</CardDescription>
    </CardHeader>
    <CardContent className="space-y-3 text-sm">
      {error && <p ref={alertRef} tabIndex={-1} role="alert" className="focus:outline-none">{error}</p>}
      <Button ref={loadButtonRef} type="button" variant="outline" onClick={() => void load()}>{t("editorial.workspace.load", "Load collections")}</Button>
      {!canWrite && <p className="text-muted-foreground">{t("editorial.workspace.readOnly", "You can view and compare collections, but not change them.")}</p>}
      {canWrite && <div className="flex gap-2">
        <Input aria-label={t("editorial.workspace.newName", "Collection name")} placeholder={t("editorial.workspace.newName", "Collection name")} value={name} maxLength={200} onChange={(e) => setName(e.target.value)} />
        <Button type="button" disabled={!name.trim()} onClick={() => void create()}>{t("editorial.workspace.create", "Create collection")}</Button>
      </div>}
      <ul ref={collectionsListRef} className="space-y-1">
        {collections.map((c) => <li key={c.id} className="flex items-center gap-2">
          <input type="checkbox" aria-label={c.name} checked={selected.includes(c.id)} onChange={(e) => setSelected((cur) => e.target.checked ? [...cur, c.id] : cur.filter((id) => id !== c.id))} />
          <button type="button" className="underline" onClick={() => void show(c.id)}>{c.name}</button>
          <span className="text-muted-foreground">{t("editorial.workspace.itemCount", "Items: {{count}}", { count: c.item_count })}</span>
        </li>)}
      </ul>
      {collections.length === 0 && <p className="text-muted-foreground">{t("editorial.workspace.empty", "No collections loaded.")}</p>}
      <Button type="button" disabled={selected.length < 2} onClick={() => void compare()}>{t("editorial.workspace.compare", "Compare selected")}</Button>
      {selected.length < 2 && <p className="text-xs text-muted-foreground">{t("editorial.workspace.compareHint", "Select two or more collections to compare.")}</p>}

      <div ref={evidenceViewRef}>
        {open && <div className="space-y-2 rounded-md border p-3">
          <p className="font-medium">{open.name}</p>
          {open.items.map((item) => <div key={item.id} className="flex items-start justify-between gap-2">
            {item.status === "unavailable"
              ? <span>{t("editorial.workspace.unavailable", "Unavailable: withdrawn or no longer eligible")}</span>
              : item.kind === "evidence"
                ? <span>{item.evidence?.source_title}: {item.evidence?.text}</span>
                : <span>{item.title} · {item.topic}</span>}
            {canWrite && <Button type="button" size="sm" variant="outline" onClick={() => void removeItem(item.id)}>{t("editorial.workspace.remove", "Remove")}</Button>}
          </div>)}
          {canWrite && <div className="flex gap-2">
            <Input aria-label={t("editorial.workspace.evidenceId", "Evidence ID")} placeholder={t("editorial.workspace.evidenceId", "Evidence ID")} value={evidenceId} maxLength={256} onChange={(e) => setEvidenceId(e.target.value)} />
            <Button type="button" disabled={!evidenceId.trim()} onClick={() => void addEvidence()}>{t("editorial.workspace.addEvidence", "Add evidence")}</Button>
            <Button type="button" variant="outline" onClick={() => void removeCollection()}>{t("editorial.workspace.deleteCollection", "Delete collection")}</Button>
          </div>}
        </div>}

        {result && <div className="space-y-2 rounded-md border p-3">
          <p className="font-medium">{t("editorial.workspace.agreement", "Shared evidence")}</p>
          {result.agreement.length === 0 && <p>{t("editorial.workspace.noAgreement", "No shared evidence.")}</p>}
          {result.agreement.map((id) => <p key={id}>{result.evidence[id]?.source_title}: {result.evidence[id]?.text}</p>)}
          {result.sets.map((s) => <div key={s.label}>
            <p className="font-medium">{t("editorial.workspace.onlyIn", "Only in {{label}}", { label: s.label })}</p>
            {s.only_here.map((id) => <p key={id}>{result.evidence[id]?.source_title}: {result.evidence[id]?.text}</p>)}
            {s.withdrawn.length + s.stale.length > 0 && <p className="text-muted-foreground">{t("editorial.workspace.withdrawn", "Withdrawn or changed: {{count}}", { count: s.withdrawn.length + s.stale.length })}</p>}
          </div>)}
          {result.potential_conflicts.length > 0 && <>
            <p className="font-medium">{t("editorial.workspace.conflicts", "Potential conflicts")}</p>
            {result.potential_conflicts.map((c) => <p key={`${c.evidence_a}-${c.evidence_b}`}>{result.evidence[c.evidence_a]?.text} / {result.evidence[c.evidence_b]?.text}</p>)}
          </>}
        </div>}
      </div>
    </CardContent>
  </Card>;
}
