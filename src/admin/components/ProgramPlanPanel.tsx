/**
 * Structured program planning for one project: ordered sessions, each with ordered teachings
 * bound to evidence IDs.
 *
 * Why only IDs are edited here: the server stores IDs and re-resolves them on every read, so a
 * teaching whose evidence was withdrawn shows as unavailable instead of lingering as copied text.
 */
import { useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { fetchWithAuth } from "@/admin/lib/api";

interface Teaching { evidence_id: string; status: "available" | "unavailable"; source_title?: string; text?: string }
interface ProgramSessionView { session_id: string; title: string; notes: string; teachings: Teaching[] }
interface Draft { session_id?: string; title: string; notes: string; evidence_ids: string }

export function ProgramPlanPanel({ projectId, organizationId, canWrite }: { projectId: string; organizationId?: string; canWrite: boolean }) {
  const { t } = useTranslation();
  const [views, setViews] = useState<ProgramSessionView[]>([]);
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [pending, setPending] = useState(false);
  const generation = useRef(0);
  // Switching project or organization must not leave the previous plan on screen.
  useLayoutEffect(() => {
    setViews([]);
    setDrafts([]);
    setError(null);
    setLoaded(false);
    setPending(false);
    return () => { generation.current += 1; };
  }, [projectId, organizationId]);
  const headers: Record<string, string> = organizationId ? { "X-Organization-ID": organizationId } : {};
  const url = `/api/editorial/projects/${encodeURIComponent(projectId)}/program`;

  const apply = (sessions: ProgramSessionView[]) => {
    setViews(sessions);
    setDrafts(sessions.map((s) => ({
      session_id: s.session_id,
      title: s.title,
      notes: s.notes,
      evidence_ids: s.teachings.map((x) => x.evidence_id).join(", "),
    })));
  };
  const call = async (init: RequestInit) => {
    if (pending || (init.method === "PUT" && (!canWrite || !loaded))) return;
    const current = ++generation.current;
    setPending(true);
    if (!init.method) setLoaded(false);
    setError(null);
    setViews([]);
    try {
      const res = await fetchWithAuth<{ program: { sessions: ProgramSessionView[] } | null }>(url, { headers, ...init });
      if (current === generation.current) {
        apply(res.program?.sessions ?? []);
        setLoaded(true);
      }
    } catch (e) {
      if (current === generation.current) setError(e instanceof Error ? e.message : t("editorial.workspace.error", "The request could not be completed."));
    } finally {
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
  const update = (index: number, patch: Partial<Draft>) => setDrafts((cur) => cur.map((d, i) => i === index ? { ...d, ...patch } : d));
  const move = (index: number) => setDrafts((cur) => index === 0 ? cur : cur.map((d, i, all) => i === index ? all[index - 1] : i === index - 1 ? all[index] : d));

  return <Card>
    <CardHeader>
      <CardTitle>{t("editorial.workspace.program.title", "Program plan")}</CardTitle>
      <CardDescription>{t("editorial.workspace.program.description", "Order the sessions and bind each teaching to an evidence ID. A teaching is shown only while its evidence remains available.")}</CardDescription>
    </CardHeader>
    <CardContent className="space-y-3 text-sm">
      {error && <p role="alert">{error}</p>}
      <Button type="button" variant="outline" disabled={pending} onClick={() => void call({})}>{t("editorial.workspace.program.load", "Load program")}</Button>
      {drafts.length === 0 && <p className="text-muted-foreground">{t("editorial.workspace.program.empty", "No program loaded.")}</p>}
      {drafts.map((draft, index) => <div key={draft.session_id ?? index} className="space-y-2 rounded-md border p-3">
        {canWrite
          ? <fieldset className="flex flex-wrap gap-2" disabled={!loaded || pending}>
            <Input aria-label={t("editorial.workspace.program.sessionTitle", "Session title")} value={draft.title} maxLength={200} onChange={(e) => update(index, { title: e.target.value })} />
            <Input aria-label={t("editorial.workspace.program.evidenceIds", "Evidence IDs (comma separated)")} value={draft.evidence_ids} onChange={(e) => update(index, { evidence_ids: e.target.value })} />
            <Button type="button" size="sm" variant="outline" disabled={index === 0} onClick={() => move(index)}>{t("editorial.workspace.program.moveUp", "Move up")}</Button>
            <Button type="button" size="sm" variant="outline" onClick={() => setDrafts((cur) => cur.filter((_, i) => i !== index))}>{t("editorial.workspace.program.remove", "Remove session")}</Button>
          </fieldset>
          : <p className="font-medium">{draft.title}</p>}
        {views.find((v) => v.session_id === draft.session_id)?.teachings.map((x) => <p key={x.evidence_id}>
          {x.status === "available" ? `${x.source_title}: ${x.text}` : t("editorial.workspace.unavailable", "Unavailable: withdrawn or no longer eligible")}
        </p>)}
      </div>)}
      {canWrite && <div className="flex gap-2">
        <Button type="button" variant="outline" disabled={!loaded || pending} onClick={() => setDrafts((cur) => [...cur, { title: "", notes: "", evidence_ids: "" }])}>{t("editorial.workspace.program.addSession", "Add session")}</Button>
        <Button type="button" disabled={!loaded || pending || drafts.length === 0} onClick={save}>{t("editorial.workspace.program.save", "Save program")}</Button>
      </div>}
    </CardContent>
  </Card>;
}
