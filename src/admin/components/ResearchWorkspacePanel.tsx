/**
 * Research collections and comparison for one editorial scope (personal or one organization).
 *
 * Why it is built this way: the server is the only source of truth. This panel never caches
 * teaching text between loads, so a source withdrawn on the server disappears the next time
 * the collection or comparison is refreshed. The organization header is the only scope
 * selector; the server re-checks membership and permission on every request.
 */
import { useEffect, useLayoutEffect, useRef, useState } from "react";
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
  // A response that arrives after the scope changed must be dropped, never shown under the new scope.
  const generation = useRef(0);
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
    return () => { generation.current += 1; };
  }, [organizationId]);
  const headers: Record<string, string> = organizationId ? { "X-Organization-ID": organizationId } : {};
  const fail = (e: unknown) => setError(e instanceof Error ? e.message : t("editorial.workspace.error", "The request could not be completed."));

  const clearEvidenceView = (message: string) => {
    activeEvidenceViewToken.current = null;
    setEvidenceViewToken(null);
    setEvidenceViewExpiresAt(null);
    setOpen(null);
    setResult(null);
    setError(message);
  };

  useEffect(() => {
    if (evidenceViewExpiresAt === null) return;
    let timer: number | undefined;
    const expire = () => {
      if (Date.now() < evidenceViewExpiresAt) return;
      generation.current += 1;
      setOpen(null);
      setResult(null);
      setCollections([]);
      setSelected([]);
      setEvidenceViewExpiresAt(null);
      setEvidenceViewToken(null);
      activeEvidenceViewToken.current = null;
      setError(t("editorial.workspace.viewExpired", "This research view expired. Reopen it to check current evidence access."));
    };
    const resume = () => expire();
    timer = window.setTimeout(expire, Math.max(0, evidenceViewExpiresAt - Date.now()));
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("pageshow", resume);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("pageshow", resume);
    };
  }, [evidenceViewExpiresAt, t]);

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
    const revalidate = async () => {
      if (stopped || inFlight || activeEvidenceViewToken.current !== evidenceViewToken) return;
      if (document.visibilityState === "hidden") return;
      inFlight = true;
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 8_000);
      try {
        const response = await fetchWithAuth<RevalidationResponse>("/api/editorial/research/views/revalidate", {
          method: "POST", headers,
          body: JSON.stringify({ view_token: evidenceViewToken }),
          signal: controller.signal,
        });
        if (stopped || activeEvidenceViewToken.current !== evidenceViewToken) return;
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
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("pageshow", onVisible);
    };
  }, [evidenceViewToken, open, result, organizationId, t]);

  const run = async (action: (current: number) => Promise<void>) => {
    const current = ++generation.current;
    setError(null);
    try {
      await action(current);
    } catch (e) {
      if (current !== generation.current) return;
      // A failed request can mean current membership or evidence access was lost.
      setCollections([]);
      setOpen(null);
      setResult(null);
      setSelected([]);
      setEvidenceViewExpiresAt(null);
      setEvidenceViewToken(null);
      activeEvidenceViewToken.current = null;
      fail(e);
    }
  };

  const load = () => run(async (current) => {
    setOpen(null);
    setResult(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    const res = await fetchWithAuth<{ collections: CollectionSummary[] }>("/api/editorial/collections", { headers });
    if (current === generation.current) setCollections(res.collections);
  });
  const show = (id: string) => run(async (current) => {
    // Remove the previous source text while a different collection is loading.
    setOpen(null);
    setResult(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    const res = await fetchWithAuth<CollectionDetail>(`/api/editorial/collections/${encodeURIComponent(id)}`, { headers });
    if (current === generation.current) {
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
  });
  const create = () => run(async (current) => {
    await fetchWithAuth("/api/editorial/collections", { method: "POST", headers, body: JSON.stringify({ name }) });
    if (current !== generation.current) return;
    setName("");
    await load();
  });
  const addEvidence = () => run(async (current) => {
    if (!open) return;
    await fetchWithAuth(`/api/editorial/collections/${encodeURIComponent(open.id)}/items`, {
      method: "POST", headers, body: JSON.stringify({ kind: "evidence", evidence_id: evidenceId.trim() }),
    });
    if (current !== generation.current) return;
    setEvidenceId("");
    await show(open.id);
  });
  const removeItem = (itemId: string) => run(async (current) => {
    if (!open) return;
    // 204 has no body, so use the raw-response helper instead of the JSON one.
    await fetchWithAuthResponse(`/api/editorial/collections/${encodeURIComponent(open.id)}/items/${encodeURIComponent(itemId)}`, { method: "DELETE", headers });
    if (current !== generation.current) return;
    await show(open.id);
  });
  const removeCollection = () => run(async (current) => {
    if (!open) return;
    await fetchWithAuthResponse(`/api/editorial/collections/${encodeURIComponent(open.id)}`, { method: "DELETE", headers });
    if (current !== generation.current) return;
    setOpen(null);
    setEvidenceViewExpiresAt(null);
    await load();
  });
  const compare = () => run(async (current) => {
    // Drop cached excerpts while the server rechecks source eligibility.
    setOpen(null);
    setResult(null);
    setEvidenceViewExpiresAt(null);
    setEvidenceViewToken(null);
    activeEvidenceViewToken.current = null;
    const sets = collections.filter((c) => selected.includes(c.id)).map((c) => ({ label: c.name, collection_id: c.id }));
    const res = await fetchWithAuth<ComparisonResult>("/api/editorial/comparisons", { method: "POST", headers, body: JSON.stringify({ sets }) });
    if (current === generation.current) {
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
      {error && <p role="alert">{error}</p>}
      <Button type="button" variant="outline" onClick={() => void load()}>{t("editorial.workspace.load", "Load collections")}</Button>
      {!canWrite && <p className="text-muted-foreground">{t("editorial.workspace.readOnly", "You can view and compare collections, but not change them.")}</p>}
      {canWrite && <div className="flex gap-2">
        <Input aria-label={t("editorial.workspace.newName", "Collection name")} placeholder={t("editorial.workspace.newName", "Collection name")} value={name} maxLength={200} onChange={(e) => setName(e.target.value)} />
        <Button type="button" disabled={!name.trim()} onClick={() => void create()}>{t("editorial.workspace.create", "Create collection")}</Button>
      </div>}
      <ul className="space-y-1">
        {collections.map((c) => <li key={c.id} className="flex items-center gap-2">
          <input type="checkbox" aria-label={c.name} checked={selected.includes(c.id)} onChange={(e) => setSelected((cur) => e.target.checked ? [...cur, c.id] : cur.filter((id) => id !== c.id))} />
          <button type="button" className="underline" onClick={() => void show(c.id)}>{c.name}</button>
          <span className="text-muted-foreground">{t("editorial.workspace.itemCount", "Items: {{count}}", { count: c.item_count })}</span>
        </li>)}
      </ul>
      {collections.length === 0 && <p className="text-muted-foreground">{t("editorial.workspace.empty", "No collections loaded.")}</p>}
      <Button type="button" disabled={selected.length < 2} onClick={() => void compare()}>{t("editorial.workspace.compare", "Compare selected")}</Button>
      {selected.length < 2 && <p className="text-xs text-muted-foreground">{t("editorial.workspace.compareHint", "Select two or more collections to compare.")}</p>}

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
    </CardContent>
  </Card>;
}
