import { useCallback, useEffect, useMemo, useState } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { KpiCard } from "@/admin/components/KpiCard";
import { fetchWithAuth } from "@/admin/lib/api";
import { toast } from "sonner";
import { AlertCircle, RefreshCw, ShieldCheck, ShieldAlert } from "lucide-react";

type UseKey = "serve" | "quote" | "render" | "export" | "publish";
const USE_KEYS: UseKey[] = ["serve", "quote", "render", "export", "publish"];

export interface GovernanceInventoryItem {
  release_id: string;
  corpus_id: string;
  source_identity: string;
  source_url: string;
  release_version: number;
  version_count: number;
  status: string;
  rights_status: string;
  rights_basis_ref: string | null;
  content_checksum: string | null;
  allowed_uses: Record<UseKey, boolean>;
  expires_at: string | null;
  review_due_at: string | null;
  expiring_soon: boolean;
  withdrawn_at: string | null;
  withdrawal_reason: string | null;
  span_count: number;
  speaker_verified_count: number;
  speaker_review_count: number;
  avg_transcription_confidence: number | null;
  correction_count: number;
  pending_outbox: number;
  dead_letter_outbox: number;
}

interface InventoryResponse {
  items: GovernanceInventoryItem[];
  summary: {
    total_sources: number;
    safe_to_serve: number;
    safe_to_quote: number;
    safe_to_render: number;
    safe_to_export: number;
    safe_to_publish: number;
    quarantined_or_revoked: number;
    expiring_soon: number;
  };
}

interface ConsistencyResponse {
  outbox_by_store: Record<string, Record<string, number>>;
  releases_by_status: Record<string, number>;
  recent_rejections: Array<{
    id?: number | string;
    source_identity?: string;
    reason?: string;
    tier?: string;
  }>;
}

interface SourceHistoryResponse {
  source_identity: string;
  versions: Array<{
    id: string;
    release_version: number;
    status: string;
    rights_status: string;
    content_checksum?: string;
    created_at?: string;
  }>;
  evidence: Array<{
    evidence_id: string;
    teacher_id?: string | null;
    speaker_verified?: boolean;
    transcription_confidence?: number | null;
    chunker_version?: string;
    content_hash?: string;
  }>;
  corrections: Array<{
    id?: string;
    evidence_id: string;
    correction_version: number;
    reason?: string;
    approved?: boolean;
  }>;
  speaker_reviews: Array<{
    evidence_id: string;
    teacher_id: string;
    evidence_ref: string;
  }>;
}

function rightsBadgeVariant(status: string): "default" | "secondary" | "destructive" | "outline" {
  if (status === "licensed") return "default";
  if (status === "quarantined" || status === "revoked") return "destructive";
  return "secondary";
}

export default function KnowledgeArchivePage() {
  const [inventory, setInventory] = useState<InventoryResponse | null>(null);
  const [consistency, setConsistency] = useState<ConsistencyResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [rightsFilter, setRightsFilter] = useState<string>("all");

  const [selected, setSelected] = useState<GovernanceInventoryItem | null>(null);
  const [history, setHistory] = useState<SourceHistoryResponse | null>(null);
  const [rightsDraft, setRightsDraft] = useState("unverified");
  const [basisDraft, setBasisDraft] = useState("");
  const [usesDraft, setUsesDraft] = useState<Record<UseKey, boolean>>({
    serve: false,
    quote: false,
    render: false,
    export: false,
    publish: false,
  });
  const [expiresDraft, setExpiresDraft] = useState("");
  const [reviewDueDraft, setReviewDueDraft] = useState("");
  const [withdrawReason, setWithdrawReason] = useState("");
  const [corrEvidenceId, setCorrEvidenceId] = useState("");
  const [corrText, setCorrText] = useState("");
  const [corrReason, setCorrReason] = useState("");
  const [speakerEvidenceId, setSpeakerEvidenceId] = useState("");
  const [speakerTeacherId, setSpeakerTeacherId] = useState("");
  const [speakerRef, setSpeakerRef] = useState("");
  const [busy, setBusy] = useState(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [inv, cons] = await Promise.all([
        fetchWithAuth<InventoryResponse>("/api/admin/governance/inventory"),
        fetchWithAuth<ConsistencyResponse>("/api/admin/governance/consistency"),
      ]);
      setInventory(inv);
      setConsistency(cons);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const selectSource = async (item: GovernanceInventoryItem) => {
    setSelected(item);
    setRightsDraft(item.rights_status);
    setBasisDraft(item.rights_basis_ref ?? "");
    setUsesDraft({ ...item.allowed_uses });
    setExpiresDraft(item.expires_at ?? "");
    setReviewDueDraft(item.review_due_at ?? "");
    setWithdrawReason("");
    try {
      const h = await fetchWithAuth<SourceHistoryResponse>(
        `/api/admin/governance/sources/${encodeURIComponent(item.source_identity)}/history`
      );
      setHistory(h);
      if (h.evidence[0]?.evidence_id) {
        setCorrEvidenceId(h.evidence[0].evidence_id);
        setSpeakerEvidenceId(h.evidence[0].evidence_id);
      }
    } catch (err) {
      toast.error(`Failed to load source history: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    return (inventory?.items ?? []).filter((item) => {
      if (rightsFilter !== "all" && item.rights_status !== rightsFilter) return false;
      if (!q) return true;
      return (
        item.source_identity.toLowerCase().includes(q) ||
        item.source_url.toLowerCase().includes(q) ||
        (item.content_checksum ?? "").toLowerCase().includes(q)
      );
    });
  }, [inventory, rightsFilter, search]);

  const handleSaveRights = async () => {
    if (!selected) return;
    setBusy(true);
    try {
      await fetchWithAuth(`/api/admin/governance/releases/${encodeURIComponent(selected.release_id)}/rights`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          rights_status: rightsDraft,
          rights_basis_ref: basisDraft || null,
          allowed_uses: usesDraft,
          expires_at: expiresDraft || null,
          review_due_at: reviewDueDraft || null,
        }),
      });
      toast.success("Rights decision saved");
      await loadAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save rights decision");
    } finally {
      setBusy(false);
    }
  };

  const handleWithdraw = async () => {
    if (!selected || !withdrawReason.trim()) return;
    setBusy(true);
    try {
      await fetchWithAuth(`/api/admin/governance/releases/${encodeURIComponent(selected.release_id)}/withdraw`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: withdrawReason.trim() }),
      });
      toast.success("Source withdrawn and revocation queued");
      await loadAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to withdraw release");
    } finally {
      setBusy(false);
    }
  };

  const handleCorrection = async () => {
    if (!corrEvidenceId.trim() || !corrText.trim()) return;
    setBusy(true);
    try {
      await fetchWithAuth("/api/admin/governance/corrections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          evidence_id: corrEvidenceId.trim(),
          corrected_text: corrText.trim(),
          reason: corrReason.trim(),
          approved: true,
        }),
      });
      toast.success("Evidence correction recorded");
      setCorrText("");
      setCorrReason("");
      if (selected) await selectSource(selected);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to record correction");
    } finally {
      setBusy(false);
    }
  };

  const handleSpeakerReview = async () => {
    if (!speakerEvidenceId.trim() || !speakerTeacherId.trim() || !speakerRef.trim()) return;
    setBusy(true);
    try {
      await fetchWithAuth("/api/admin/governance/speaker-reviews", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          evidence_id: speakerEvidenceId.trim(),
          teacher_id: speakerTeacherId.trim(),
          evidence_ref: speakerRef.trim(),
        }),
      });
      toast.success("Speaker verification review recorded");
      setSpeakerRef("");
      if (selected) await selectSource(selected);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save speaker review");
    } finally {
      setBusy(false);
    }
  };

  const handleReleaseAction = async (releaseId: string, action: "approve" | "activate" | "reject") => {
    setBusy(true);
    try {
      await fetchWithAuth(`/api/admin/source-releases/${encodeURIComponent(releaseId)}/${action}`, {
        method: "POST",
      });
      toast.success(`Release ${action}d`);
      await loadAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : `Failed to ${action} release`);
    } finally {
      setBusy(false);
    }
  };

  const handleDrainOutbox = async () => {
    setBusy(true);
    try {
      await fetchWithAuth("/api/admin/evidence/outbox/drain?sync=true", { method: "POST" });
      toast.success("Outbox drain executed");
      await loadAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to drain outbox");
    } finally {
      setBusy(false);
    }
  };

  if (loading) {
    return (
      <div className="p-6 text-sm text-muted-foreground" role="status">
        Loading knowledge archive governance…
      </div>
    );
  }

  if (error || !inventory) {
    return (
      <div className="p-6 space-y-3">
        <div className="flex items-center gap-2 text-destructive font-medium" role="alert">
          <AlertCircle className="h-5 w-5" />
          Failed to load governance archive: {error ?? "Unknown error"}
        </div>
        <Button variant="outline" size="sm" onClick={() => void loadAll()}>
          Retry
        </Button>
      </div>
    );
  }

  const { summary } = inventory;

  return (
    <div className="p-4 space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight flex items-center gap-2">
            <ShieldCheck className="h-6 w-6 text-primary" />
            Knowledge Archive &amp; Rights Governance
          </h1>
          <p className="text-sm text-muted-foreground">
            Verify source rights, allowed uses (serve, quote, render, export, publish), speaker provenance, corrections, and store consistency.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void loadAll()}>
          <RefreshCw className="h-4 w-4 mr-1.5" />
          Refresh
        </Button>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <KpiCard label="Total Sources" value={String(summary.total_sources)} />
        <KpiCard label="Safe to Serve / Quote" value={`${summary.safe_to_serve} / ${summary.safe_to_quote}`} />
        <KpiCard label="Safe to Render / Publish" value={`${summary.safe_to_render} / ${summary.safe_to_publish}`} />
        <KpiCard
          label="Quarantined / Expiring"
          value={`${summary.quarantined_or_revoked} / ${summary.expiring_soon}`}
          tone={summary.quarantined_or_revoked > 0 || summary.expiring_soon > 0 ? "warn" : "default"}
        />
      </div>

      <Tabs defaultValue="inventory">
        <TabsList>
          <TabsTrigger value="inventory">Source Inventory &amp; Rights</TabsTrigger>
          <TabsTrigger value="consistency">Cross-Store Consistency &amp; Releases</TabsTrigger>
        </TabsList>

        <TabsContent value="inventory" className="space-y-4 mt-4">
          <div className="flex flex-wrap gap-2 items-center">
            <Input
              aria-label="Filter sources"
              placeholder="Search source identity, URL, or SHA-256 hash…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="max-w-sm"
            />
            {(["all", "licensed", "unverified", "quarantined", "revoked"] as const).map((status) => (
              <Button
                key={status}
                size="sm"
                variant={rightsFilter === status ? "default" : "outline"}
                onClick={() => setRightsFilter(status)}
              >
                {status}
              </Button>
            ))}
          </div>

          <Card>
            <CardContent className="p-0 overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="bg-muted/50 border-b text-left">
                  <tr>
                    <th className="p-3 font-medium">Source &amp; Hash</th>
                    <th className="p-3 font-medium">Version</th>
                    <th className="p-3 font-medium">Rights &amp; Dates</th>
                    <th className="p-3 font-medium">Allowed Uses</th>
                    <th className="p-3 font-medium">Speaker &amp; Transcript</th>
                    <th className="p-3 font-medium">Outbox</th>
                    <th className="p-3 font-medium">Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredItems.map((item) => (
                    <tr key={item.release_id} className="border-b last:border-0">
                      <td className="p-3 space-y-1">
                        <div className="font-mono font-medium">{item.source_identity}</div>
                        <div className="text-muted-foreground truncate max-w-[220px]">{item.source_url}</div>
                        <div className="font-mono text-[10px] text-muted-foreground">
                          hash: {(item.content_checksum ?? "none").slice(0, 12)}
                        </div>
                      </td>
                      <td className="p-3">
                        <div>v{item.release_version} ({item.version_count} total)</div>
                        <Badge variant="outline" className="mt-1">{item.status}</Badge>
                      </td>
                      <td className="p-3 space-y-1">
                        <Badge variant={rightsBadgeVariant(item.rights_status)}>{item.rights_status}</Badge>
                        {item.rights_basis_ref && <div className="text-[11px]">{item.rights_basis_ref}</div>}
                        {item.expires_at && <div className="text-[10px] text-muted-foreground">exp: {item.expires_at.slice(0, 10)}</div>}
                        {item.withdrawn_at && <div className="text-[10px] text-destructive">withdrawn</div>}
                      </td>
                      <td className="p-3">
                        <div className="flex flex-wrap gap-1">
                          {USE_KEYS.map((u) => (
                            <Badge key={u} variant={item.allowed_uses[u] ? "default" : "outline"} className="text-[10px]">
                              {u}: {item.allowed_uses[u] ? "ok" : "blocked"}
                            </Badge>
                          ))}
                        </div>
                      </td>
                      <td className="p-3 space-y-1">
                        <div>{item.speaker_verified_count}/{item.span_count} verified</div>
                        <div className="text-muted-foreground">
                          ASR conf: {item.avg_transcription_confidence ?? "—"} · corr: {item.correction_count}
                        </div>
                      </td>
                      <td className="p-3">
                        <div>pending: {item.pending_outbox}</div>
                        <div className={item.dead_letter_outbox > 0 ? "text-destructive font-medium" : ""}>
                          dead: {item.dead_letter_outbox}
                        </div>
                      </td>
                      <td className="p-3 space-x-1 whitespace-nowrap">
                        <Button size="sm" variant="outline" onClick={() => void selectSource(item)}>
                          Manage
                        </Button>
                        {item.status === "pending" && (
                          <Button size="sm" variant="secondary" disabled={busy} onClick={() => void handleReleaseAction(item.release_id, "approve")}>
                            Approve
                          </Button>
                        )}
                        {item.status === "approved" && (
                          <Button size="sm" disabled={busy} onClick={() => void handleReleaseAction(item.release_id, "activate")}>
                            Activate
                          </Button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </CardContent>
          </Card>

          {selected && (
            <Card>
              <CardHeader>
                <CardTitle className="text-base">Manage Source: {selected.source_identity}</CardTitle>
                <CardDescription>
                  Release {selected.release_id} · v{selected.release_version} · checksum {selected.content_checksum}
                </CardDescription>
              </CardHeader>
              <CardContent className="grid grid-cols-1 lg:grid-cols-2 gap-6 text-xs">
                <div className="space-y-3">
                  <div className="font-semibold">Rights, Allowed Uses &amp; Expiration</div>
                  <div className="flex flex-wrap gap-2">
                    {(["unverified", "licensed", "quarantined", "revoked"] as const).map((st) => (
                      <Button
                        key={st}
                        type="button"
                        size="sm"
                        variant={rightsDraft === st ? "default" : "outline"}
                        onClick={() => setRightsDraft(st)}
                      >
                        {st}
                      </Button>
                    ))}
                  </div>
                  <Input
                    aria-label="Rights basis reference"
                    placeholder="Rights basis ref (e.g. CONTENT-RIGHTS#row-12)"
                    value={basisDraft}
                    onChange={(e) => setBasisDraft(e.target.value)}
                  />
                  <div className="flex flex-wrap gap-3">
                    {USE_KEYS.map((u) => (
                      <label key={u} className="flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={usesDraft[u]}
                          onChange={(e) => setUsesDraft((prev) => ({ ...prev, [u]: e.target.checked }))}
                        />
                        {u}
                      </label>
                    ))}
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <Input
                      aria-label="Expires at"
                      placeholder="expires_at ISO timestamp"
                      value={expiresDraft}
                      onChange={(e) => setExpiresDraft(e.target.value)}
                    />
                    <Input
                      aria-label="Review due at"
                      placeholder="review_due_at ISO timestamp"
                      value={reviewDueDraft}
                      onChange={(e) => setReviewDueDraft(e.target.value)}
                    />
                  </div>
                  <Button size="sm" disabled={busy} onClick={() => void handleSaveRights()}>
                    Save Rights Decision
                  </Button>

                  <div className="pt-3 border-t space-y-2">
                    <div className="font-semibold flex items-center gap-1.5 text-destructive">
                      <ShieldAlert className="h-4 w-4" />
                      Withdrawal &amp; Takedown
                    </div>
                    <div className="flex gap-2">
                      <Input
                        aria-label="Withdrawal reason"
                        placeholder="Mandatory withdrawal reason"
                        value={withdrawReason}
                        onChange={(e) => setWithdrawReason(e.target.value)}
                      />
                      <Button
                        size="sm"
                        variant="destructive"
                        disabled={busy || !withdrawReason.trim()}
                        onClick={() => void handleWithdraw()}
                      >
                        Withdraw Release
                      </Button>
                    </div>
                  </div>
                </div>

                <div className="space-y-4">
                  <div>
                    <div className="font-semibold mb-1">Version History ({history?.versions.length ?? 0})</div>
                    <div className="space-y-1 max-h-28 overflow-y-auto border rounded p-2">
                      {(history?.versions ?? []).map((v) => (
                        <div key={v.id} className="flex justify-between font-mono text-[11px]">
                          <span>v{v.release_version} · {v.status} · {v.rights_status}</span>
                          <span>{(v.content_checksum ?? "").slice(0, 12)}</span>
                        </div>
                      ))}
                    </div>
                  </div>

                  <div className="space-y-2 border-t pt-3">
                    <div className="font-semibold">Record Evidence Correction (immutable original preserved)</div>
                    <Input
                      aria-label="Correction evidence ID"
                      placeholder="Evidence ID"
                      value={corrEvidenceId}
                      onChange={(e) => setCorrEvidenceId(e.target.value)}
                    />
                    <Input
                      aria-label="Corrected text"
                      placeholder="Corrected verbatim transcript text"
                      value={corrText}
                      onChange={(e) => setCorrText(e.target.value)}
                    />
                    <div className="flex gap-2">
                      <Input
                        aria-label="Correction reason"
                        placeholder="Reason for correction"
                        value={corrReason}
                        onChange={(e) => setCorrReason(e.target.value)}
                      />
                      <Button size="sm" disabled={busy || !corrEvidenceId.trim() || !corrText.trim()} onClick={() => void handleCorrection()}>
                        Save Correction
                      </Button>
                    </div>
                  </div>

                  <div className="space-y-2 border-t pt-3">
                    <div className="font-semibold">Speaker Verification Review</div>
                    <div className="grid grid-cols-3 gap-2">
                      <Input
                        aria-label="Speaker evidence ID"
                        placeholder="Evidence ID"
                        value={speakerEvidenceId}
                        onChange={(e) => setSpeakerEvidenceId(e.target.value)}
                      />
                      <Input
                        aria-label="Teacher ID"
                        placeholder="teacher_id"
                        value={speakerTeacherId}
                        onChange={(e) => setSpeakerTeacherId(e.target.value)}
                      />
                      <Input
                        aria-label="Speaker evidence reference"
                        placeholder="ECAPA / human ref"
                        value={speakerRef}
                        onChange={(e) => setSpeakerRef(e.target.value)}
                      />
                    </div>
                    <Button size="sm" disabled={busy || !speakerEvidenceId.trim() || !speakerTeacherId.trim() || !speakerRef.trim()} onClick={() => void handleSpeakerReview()}>
                      Record Speaker Review
                    </Button>
                  </div>
                </div>
              </CardContent>
            </Card>
          )}
        </TabsContent>

        <TabsContent value="consistency" className="space-y-4 mt-4">
          <Card>
            <CardHeader className="flex flex-row items-center justify-between">
              <div>
                <CardTitle className="text-base">Cross-Store Outbox Consistency</CardTitle>
                <CardDescription>Qdrant, Memgraph, and OKF synchronization status per target store.</CardDescription>
              </div>
              <Button size="sm" disabled={busy} onClick={() => void handleDrainOutbox()}>
                Drain Outbox Sync
              </Button>
            </CardHeader>
            <CardContent className="grid grid-cols-1 md:grid-cols-3 gap-3 text-xs">
              {Object.entries(consistency?.outbox_by_store ?? {}).map(([store, counts]) => (
                <div key={store} className="border rounded p-3 space-y-1">
                  <div className="font-semibold uppercase">{store}</div>
                  {Object.entries(counts).map(([status, count]) => (
                    <div key={status} className="flex justify-between">
                      <span>{status}</span>
                      <span className="font-mono">{count}</span>
                    </div>
                  ))}
                </div>
              ))}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="text-base">Corpus Releases &amp; Gate Rejections</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-xs">
              <div className="flex flex-wrap gap-2">
                {Object.entries(consistency?.releases_by_status ?? {}).map(([st, cnt]) => (
                  <Badge key={st} variant="outline">{st}: {cnt}</Badge>
                ))}
              </div>
              <div className="space-y-1">
                {(consistency?.recent_rejections ?? []).map((rej, idx) => (
                  <div key={String(rej.id ?? idx)} className="flex justify-between border-b py-1 font-mono">
                    <span>{rej.source_identity ?? "unknown"}</span>
                    <span>{rej.tier ?? ""} · {rej.reason ?? ""}</span>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>
    </div>
  );
}
