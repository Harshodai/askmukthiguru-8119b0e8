import { useCallback, useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Loader2,
  RefreshCw,
  FileText,
  BookOpen,
  CheckCircle,
  XCircle,
  AlertCircle,
  Sparkles,
  ListChecks,
  ShieldCheck,
  Play,
} from "lucide-react";
import { toast } from "sonner";
import {
  listOkfEntries,
  compileOkfIndex,
  extractOkfEntries,
  triageOkfStaging,
  listOkfReviewQueue,
  approveOkfReview,
  rejectOkfReview,
  listGovernedOkfReviews,
  upsertGovernedOkfReview,
  decideGovernedOkfReview,
  drainOkfOutbox,
  type OkfEntry,
  type OkfReviewItem,
  type OkfTriageResult,
} from "@/admin/lib/api";
import type { CorpusSyncOutboxRow, GovernedOkfReview } from "@/admin/types";

const TYPES = ["teaching", "practice", "glossary", "qa", "reflection"];

type ReviewEntry = {
  type?: string;
  title?: string;
  body?: string;
  description?: string;
  source?: string;
};

function getReviewEntry(entry: unknown): ReviewEntry {
  if (!entry || typeof entry !== "object") return {};
  const e = entry as Record<string, unknown>;
  return {
    type: typeof e.type === "string" ? e.type : undefined,
    title: typeof e.title === "string" ? e.title : undefined,
    body: typeof e.body === "string" ? e.body : undefined,
    description: typeof e.description === "string" ? e.description : undefined,
    source: typeof e.source === "string" ? e.source : undefined,
  };
}

function VerifiedBadge({ verified }: { verified?: { by?: string; at?: string } }) {
  if (!verified || !verified.by) {
    return (
      <Badge variant="outline" className="text-amber-400 border-amber-500/30">
        unverified
      </Badge>
    );
  }
  const isHuman = typeof verified.by === "string" && verified.by.startsWith("human:");
  const name =
    typeof verified.by === "string"
      ? verified.by.replace("human:", "").replace("machine:", "")
      : "verified";
  return (
    <Badge variant="secondary" className={isHuman ? "text-emerald-400" : "text-blue-400"}>
      {isHuman ? "✓" : "●"} {name || "verified"}
    </Badge>
  );
}

export default function OkfManagerPage() {
  const [entries, setEntries] = useState<OkfEntry[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [compiling, setCompiling] = useState(false);
  const [extracting, setExtracting] = useState(false);
  const [triaging, setTriaging] = useState(false);
  const [triageResult, setTriageResult] = useState<OkfTriageResult | null>(null);
  const [typeFilter, setTypeFilter] = useState<string>("");

  const [reviewItems, setReviewItems] = useState<OkfReviewItem[]>([]);
  const [reviewStatus, setReviewStatus] = useState<"pending" | "rejected">("pending");
  const [reviewLoading, setReviewLoading] = useState(false);
  const [tab, setTab] = useState("entries");

  // Governed OKF & Outbox state
  const [governedReviews, setGovernedReviews] = useState<GovernedOkfReview[]>([]);
  const [outboxRows, setOutboxRows] = useState<CorpusSyncOutboxRow[]>([]);
  const [governedLoading, setGovernedLoading] = useState(false);
  const [draining, setDraining] = useState(false);
  const [savingReview, setSavingReview] = useState(false);
  const [govEvidenceId, setGovEvidenceId] = useState("");
  const [govTenantId, setGovTenantId] = useState("oneness");
  const [govTitle, setGovTitle] = useState("");
  const [govBody, setGovBody] = useState("");
  const [govConcepts, setGovConcepts] = useState("");
  const [govReviewRef, setGovReviewRef] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await listOkfEntries(typeFilter || undefined);
      setEntries(Array.isArray(res?.entries) ? res.entries : []);
      setTotal(typeof res?.total === "number" ? res.total : (res?.entries?.length ?? 0));
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Failed to load OKF entries");
      setEntries([]);
      setTotal(0);
    } finally {
      setLoading(false);
    }
  }, [typeFilter]);

  const loadReviewQueue = useCallback(async (statusFilter: "pending" | "rejected" = reviewStatus) => {
    setReviewLoading(true);
    try {
      const items = await listOkfReviewQueue(statusFilter);
      setReviewItems(Array.isArray(items) ? items : []);
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Failed to load OKF review queue");
      setReviewItems([]);
    } finally {
      setReviewLoading(false);
    }
  }, [reviewStatus]);

  const loadGoverned = useCallback(async () => {
    setGovernedLoading(true);
    try {
      const res = await listGovernedOkfReviews();
      setGovernedReviews(Array.isArray(res?.reviews) ? res.reviews : []);
      setOutboxRows(Array.isArray(res?.outbox) ? res.outbox : []);
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Failed to load governed OKF reviews");
      setGovernedReviews([]);
      setOutboxRows([]);
    } finally {
      setGovernedLoading(false);
    }
  }, []);

  async function compile() {
    setCompiling(true);
    try {
      const res = await compileOkfIndex();
      if (res?.status === "queued") {
        toast.success(`OKF compile queued (task ${res.task_id ?? "celery"})`);
      } else {
        toast.success(`OKF compiled → ${res?.path ?? "index"}`);
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Compile failed");
    } finally {
      setCompiling(false);
    }
  }

  async function handleExtract() {
    setExtracting(true);
    try {
      const res = await extractOkfEntries({ limit: 20, mode: "celery" });
      if (res?.status === "queued") {
        toast.success(`OKF extraction queued (task ${res.task_id ?? "celery"})`);
      } else {
        toast.success(`Extracted ${res?.entries_written ?? 0} OKF entries to staging`);
      }
      if (tab === "review") {
        void loadReviewQueue(reviewStatus);
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "OKF extraction failed");
    } finally {
      setExtracting(false);
    }
  }

  async function handleTriage() {
    setTriaging(true);
    try {
      const res = await triageOkfStaging();
      setTriageResult(res);
      toast.success(
        `Triaged ${res?.total ?? 0} staged entries (${res?.counts?.high ?? 0} high, ${res?.counts?.medium ?? 0} medium, ${res?.counts?.low ?? 0} low)`,
      );
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Staging triage failed");
    } finally {
      setTriaging(false);
    }
  }

  async function handleApprove(id: string) {
    try {
      const res = await approveOkfReview(id);
      const fileName = res?.file ? res.file.split("/").pop() : "entry";
      toast.success(`Approved → ${fileName ?? "entry"}`);
      void loadReviewQueue(reviewStatus);
      void load();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Approve failed");
    }
  }

  async function handleReject(id: string) {
    try {
      await rejectOkfReview(id, "Rejected by admin");
      toast.success("Entry rejected");
      void loadReviewQueue(reviewStatus);
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "Reject failed");
    }
  }

  async function handleCreateGovernedReview(e: React.FormEvent) {
    e.preventDefault();
    if (!govEvidenceId.trim() || !govTitle.trim() || !govBody.trim() || !govReviewRef.trim()) {
      toast.error("Evidence ID, title, body, and review ref are required");
      return;
    }
    setSavingReview(true);
    try {
      await upsertGovernedOkfReview({
        evidence_id: govEvidenceId.trim(),
        tenant_id: govTenantId.trim() || "oneness",
        title: govTitle.trim(),
        body: govBody.trim(),
        concepts: govConcepts
          .split(",")
          .map((c) => c.trim())
          .filter(Boolean),
        review_ref: govReviewRef.trim(),
        review_status: "approved",
      });
      toast.success("Governed OKF review saved & outbox enqueued");
      setGovTitle("");
      setGovBody("");
      setGovConcepts("");
      setGovReviewRef("");
      await loadGoverned();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save governed OKF review");
    } finally {
      setSavingReview(false);
    }
  }

  async function handleGovernedDecision(reviewId: string, decision: "approved" | "rejected") {
    try {
      await decideGovernedOkfReview(reviewId, decision);
      toast.success(`Governed review marked ${decision}`);
      await loadGoverned();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to update governed review");
    }
  }

  async function handleDrainOutbox() {
    setDraining(true);
    try {
      const res = await drainOkfOutbox(true);
      toast.success(`OKF outbox drained (${res?.delivered ?? res?.counts?.okf ?? 0} delivered)`);
      await loadGoverned();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to drain OKF outbox");
    } finally {
      setDraining(false);
    }
  }

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (tab === "review") void loadReviewQueue(reviewStatus);
    if (tab === "governed") void loadGoverned();
  }, [tab, reviewStatus, loadReviewQueue, loadGoverned]);

  const handleRefresh = () => {
    if (tab === "review") void loadReviewQueue(reviewStatus);
    else if (tab === "governed") void loadGoverned();
    else void load();
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold flex items-center gap-2">
            <BookOpen className="w-6 h-6" /> OKF Knowledge Manager
          </h1>
          <p className="text-sm text-muted-foreground mt-1">
            Open Knowledge Format entries — markdown + YAML frontmatter, compiled index, and governed projection outbox.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            onClick={handleRefresh}
            disabled={loading || reviewLoading || governedLoading}
          >
            {loading || reviewLoading || governedLoading ? (
              <Loader2 className="w-4 h-4 animate-spin mr-1" />
            ) : (
              <RefreshCw className="w-4 h-4 mr-1" />
            )}
            Refresh
          </Button>
          <Button variant="outline" onClick={handleExtract} disabled={extracting}>
            {extracting ? (
              <Loader2 className="w-4 h-4 animate-spin mr-1" />
            ) : (
              <Sparkles className="w-4 h-4 mr-1" />
            )}
            Extract OKF
          </Button>
          <Button variant="outline" onClick={handleTriage} disabled={triaging}>
            {triaging ? (
              <Loader2 className="w-4 h-4 animate-spin mr-1" />
            ) : (
              <ListChecks className="w-4 h-4 mr-1" />
            )}
            Triage Staging
          </Button>
          <Button onClick={compile} disabled={compiling} className="bg-ojas hover:bg-ojas/90">
            {compiling ? (
              <Loader2 className="w-4 h-4 animate-spin mr-1" />
            ) : (
              <FileText className="w-4 h-4 mr-1" />
            )}
            Compile Index
          </Button>
        </div>
      </div>

      {triageResult && (
        <Card className="border-primary/20">
          <CardHeader className="pb-2">
            <CardTitle className="text-sm flex items-center justify-between">
              <span>Staging Triage Results ({triageResult.total} files)</span>
              <div className="flex gap-2 text-xs">
                <Badge variant="secondary" className="text-emerald-400">
                  High: {triageResult.counts?.high ?? 0}
                </Badge>
                <Badge variant="outline" className="text-amber-400">
                  Medium: {triageResult.counts?.medium ?? 0}
                </Badge>
                <Badge variant="destructive">Low: {triageResult.counts?.low ?? 0}</Badge>
              </div>
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-1.5 max-h-48 overflow-y-auto text-xs">
            {[
              ...(triageResult.entries?.high ?? []).map((x) => ({ ...x, tier: "high" })),
              ...(triageResult.entries?.medium ?? []).map((x) => ({ ...x, tier: "medium" })),
              ...(triageResult.entries?.low ?? []).map((x) => ({ ...x, tier: "low" })),
            ].map((item) => (
              <div
                key={item.path}
                className="flex items-center justify-between border-b border-border/40 pb-1 last:border-0 gap-2"
              >
                <span className="font-medium truncate">{item.title}</span>
                <div className="flex items-center gap-2 shrink-0">
                  {item.teacher && <Badge variant="outline">{item.teacher}</Badge>}
                  <span className="font-mono tabular-nums">score {item.score}</span>
                </div>
              </div>
            ))}
          </CardContent>
        </Card>
      )}

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <TabsTrigger value="entries">Entries ({total})</TabsTrigger>
          <TabsTrigger value="review" className="relative">
            Review Queue
            {reviewStatus === "pending" && (reviewItems ?? []).length > 0 && (
              <span className="ml-1.5 w-5 h-5 rounded-full bg-ojas text-white text-[10px] flex items-center justify-center">
                {(reviewItems ?? []).length}
              </span>
            )}
          </TabsTrigger>
          <TabsTrigger value="governed" className="gap-1.5">
            <ShieldCheck className="w-3.5 h-3.5" />
            Governed OKF & Outbox
          </TabsTrigger>
        </TabsList>

        <TabsContent value="entries">
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center justify-between">
                <span>All Entries</span>
                <select
                  value={typeFilter}
                  onChange={(e) => setTypeFilter(e.target.value)}
                  className="text-sm border rounded px-2 py-1 bg-background"
                >
                  <option value="">All types</option>
                  {TYPES.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </CardTitle>
            </CardHeader>
            <CardContent>
              {(entries ?? []).length === 0 && !loading ? (
                <p className="text-sm text-muted-foreground text-center py-8">
                  No entries loaded. Click Refresh.
                </p>
              ) : (
                <div className="space-y-3">
                  {(entries ?? []).map((e, idx) => (
                    <div
                      key={e?.title ? `${e.title}-${idx}` : `entry-${idx}`}
                      className="border rounded-lg p-3"
                    >
                      <div className="flex items-center gap-2 mb-1 flex-wrap">
                        <Badge variant="secondary">{e?.type ?? "entry"}</Badge>
                        <span className="font-medium">{e?.title ?? "Untitled"}</span>
                        <VerifiedBadge verified={e?.verified} />
                      </div>
                      {e?.source && <p className="text-xs text-muted-foreground">{e.source}</p>}
                      {(e?.tags?.length ?? 0) > 0 && (
                        <div className="flex flex-wrap gap-1 mt-1">
                          {(e?.tags ?? []).map((t, tIdx) => (
                            <span
                              key={`${t}-${tIdx}`}
                              className="text-[10px] px-1.5 py-0.5 bg-muted rounded"
                            >
                              {t}
                            </span>
                          ))}
                        </div>
                      )}
                      {e?.body_preview && (
                        <p className="text-xs text-muted-foreground mt-2 line-clamp-2">
                          {e.body_preview}
                        </p>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="review">
          <Card>
            <CardHeader className="flex flex-row items-center justify-between gap-2">
              <CardTitle>
                {reviewStatus === "pending" ? "Pending Review" : "Rejected Entries"} (
                {(reviewItems ?? []).length})
              </CardTitle>
              <div className="flex gap-1.5">
                <Button
                  size="sm"
                  variant={reviewStatus === "pending" ? "default" : "outline"}
                  onClick={() => setReviewStatus("pending")}
                >
                  Pending
                </Button>
                <Button
                  size="sm"
                  variant={reviewStatus === "rejected" ? "default" : "outline"}
                  onClick={() => setReviewStatus("rejected")}
                >
                  Rejected
                </Button>
              </div>
            </CardHeader>
            <CardContent>
              {reviewLoading ? (
                <div className="flex justify-center py-8">
                  <Loader2 className="w-6 h-6 animate-spin text-ojas" />
                </div>
              ) : (reviewItems ?? []).length === 0 ? (
                <div className="text-center py-8 space-y-2">
                  <CheckCircle className="w-10 h-10 text-emerald-500/50 mx-auto" />
                  <p className="text-sm text-muted-foreground">
                    No {reviewStatus} entries to review.
                  </p>
                </div>
              ) : (
                <div className="space-y-4">
                  {(reviewItems ?? []).map((item) => {
                    const entry = getReviewEntry(item?.entry_json ?? {});
                    const sourceLabel = item.source_video_title || entry.source || item.source_video_id;
                    return (
                      <div key={item.id} className="border rounded-lg p-4 space-y-3">
                        <div className="flex items-start justify-between gap-4">
                          <div className="space-y-1 flex-1 min-w-0">
                            <div className="flex items-center gap-2 flex-wrap">
                              <Badge variant="secondary">{entry.type ?? "teaching"}</Badge>
                              <span className="font-medium truncate">
                                {entry.title ?? "Untitled"}
                              </span>
                              <Badge
                                variant="outline"
                                className={
                                  reviewStatus === "rejected"
                                    ? "text-destructive border-destructive/40"
                                    : "text-amber-400 border-amber-500/30"
                                }
                              >
                                <AlertCircle className="w-3 h-3 mr-1" /> {reviewStatus}
                              </Badge>
                              {item.guru_slug && item.guru_slug !== "default" && (
                                <Badge variant="outline">{item.guru_slug}</Badge>
                              )}
                            </div>
                            {sourceLabel && (
                              <p className="text-xs text-muted-foreground truncate">
                                Source: {sourceLabel}
                              </p>
                            )}
                          </div>
                          {reviewStatus === "pending" && (
                            <div className="flex gap-2 shrink-0">
                              <Button
                                size="sm"
                                variant="default"
                                className="bg-emerald-600 hover:bg-emerald-700 h-8 px-3 text-xs"
                                onClick={() => handleApprove(item.id)}
                              >
                                <CheckCircle className="w-3.5 h-3.5 mr-1" /> Approve
                              </Button>
                              <Button
                                size="sm"
                                variant="destructive"
                                className="h-8 px-3 text-xs"
                                onClick={() => handleReject(item.id)}
                              >
                                <XCircle className="w-3.5 h-3.5 mr-1" /> Reject
                              </Button>
                            </div>
                          )}
                        </div>
                        {entry.body && (
                          <p className="text-xs text-muted-foreground line-clamp-3">{entry.body}</p>
                        )}
                        {item.reviewer_notes && (
                          <p className="text-[10px] text-amber-400/70 italic">
                            Notes: {item.reviewer_notes}
                          </p>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="governed" className="space-y-4">
          <Card>
            <CardHeader className="flex flex-row items-center justify-between gap-2">
              <CardTitle className="text-base">
                Governed OKF Reviews & Projection Outbox
              </CardTitle>
              <Button
                size="sm"
                variant="outline"
                onClick={handleDrainOutbox}
                disabled={draining}
              >
                {draining ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin mr-1" />
                ) : (
                  <Play className="w-3.5 h-3.5 mr-1" />
                )}
                Drain Outbox
              </Button>
            </CardHeader>
            <CardContent className="space-y-4">
              <form onSubmit={handleCreateGovernedReview} className="grid gap-3 border rounded-lg p-3">
                <div className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  New Governed OKF Note
                </div>
                <div className="grid sm:grid-cols-3 gap-2">
                  <div>
                    <Label className="text-xs">Evidence ID</Label>
                    <Input
                      value={govEvidenceId}
                      onChange={(e) => setGovEvidenceId(e.target.value)}
                      placeholder="ev_..."
                      className="h-8 text-xs font-mono"
                    />
                  </div>
                  <div>
                    <Label className="text-xs">Tenant ID</Label>
                    <Input
                      value={govTenantId}
                      onChange={(e) => setGovTenantId(e.target.value)}
                      placeholder="oneness"
                      className="h-8 text-xs"
                    />
                  </div>
                  <div>
                    <Label className="text-xs">Review Ref</Label>
                    <Input
                      value={govReviewRef}
                      onChange={(e) => setGovReviewRef(e.target.value)}
                      placeholder="OKF-2026-001"
                      className="h-8 text-xs"
                    />
                  </div>
                </div>
                <div className="grid sm:grid-cols-2 gap-2">
                  <div>
                    <Label className="text-xs">Title</Label>
                    <Input
                      value={govTitle}
                      onChange={(e) => setGovTitle(e.target.value)}
                      placeholder="Reviewed concept title"
                      className="h-8 text-xs"
                    />
                  </div>
                  <div>
                    <Label className="text-xs">Concepts (comma-separated)</Label>
                    <Input
                      value={govConcepts}
                      onChange={(e) => setGovConcepts(e.target.value)}
                      placeholder="beautiful state, presence"
                      className="h-8 text-xs"
                    />
                  </div>
                </div>
                <div>
                  <Label className="text-xs">Reviewed Note Body</Label>
                  <Textarea
                    rows={2}
                    value={govBody}
                    onChange={(e) => setGovBody(e.target.value)}
                    placeholder="Concise summary grounded in canonical evidence..."
                    className="text-xs"
                  />
                </div>
                <div className="flex justify-end">
                  <Button type="submit" size="sm" disabled={savingReview}>
                    {savingReview && <Loader2 className="w-3.5 h-3.5 animate-spin mr-1" />}
                    Save Governed Review
                  </Button>
                </div>
              </form>

              {governedLoading ? (
                <div className="flex justify-center py-6">
                  <Loader2 className="w-5 h-5 animate-spin text-ojas" />
                </div>
              ) : (
                <div className="grid md:grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                      evidence_okf_reviews ({governedReviews.length})
                    </h3>
                    {governedReviews.length === 0 ? (
                      <p className="text-xs text-muted-foreground">No governed OKF reviews yet.</p>
                    ) : (
                      governedReviews.map((rev) => (
                        <div key={rev.review_id} className="border rounded-md p-3 space-y-1.5 text-xs">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-medium truncate">{rev.title}</span>
                            <div className="flex items-center gap-1 shrink-0">
                              <Badge
                                variant={rev.review_status === "approved" ? "secondary" : "destructive"}
                              >
                                {rev.review_status}
                              </Badge>
                              <Badge variant={rev.projection_in_sync ? "secondary" : "outline"}>
                                {rev.projection_in_sync
                                  ? "projected"
                                  : rev.projected
                                    ? "stale projection"
                                    : "unprojected"}
                              </Badge>
                            </div>
                          </div>
                          <div className="font-mono text-[11px] text-muted-foreground truncate">
                            {rev.evidence_id} · ref {rev.review_ref}
                          </div>
                          <div className="flex gap-1.5 pt-1">
                            <Button
                              size="sm"
                              variant="outline"
                              className="h-7 text-xs"
                              disabled={rev.review_status === "approved"}
                              onClick={() => handleGovernedDecision(rev.review_id, "approved")}
                            >
                              Approve
                            </Button>
                            <Button
                              size="sm"
                              variant="destructive"
                              className="h-7 text-xs"
                              disabled={rev.review_status === "rejected"}
                              onClick={() => handleGovernedDecision(rev.review_id, "rejected")}
                            >
                              Reject
                            </Button>
                          </div>
                        </div>
                      ))
                    )}
                  </div>

                  <div className="space-y-2">
                    <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                      corpus_sync_outbox (target_store=okf, {outboxRows.length})
                    </h3>
                    {outboxRows.length === 0 ? (
                      <p className="text-xs text-muted-foreground">No OKF outbox deliveries queued.</p>
                    ) : (
                      outboxRows.map((row) => (
                        <div key={row.id} className="border rounded-md p-2.5 text-xs space-y-1">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-mono truncate">{row.evidence_id || row.source_id}</span>
                            <Badge
                              variant={
                                row.status === "completed"
                                  ? "secondary"
                                  : row.status === "dead_letter"
                                    ? "destructive"
                                    : "outline"
                              }
                            >
                              {row.status}
                            </Badge>
                          </div>
                          {row.last_error && (
                            <p className="text-[11px] text-destructive truncate">{row.last_error}</p>
                          )}
                        </div>
                      ))
                    )}
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>
    </div>
  );
}
