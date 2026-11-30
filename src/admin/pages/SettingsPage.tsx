import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { Slider } from "@/components/ui/slider";
import { Button } from "@/components/ui/button";
import { useEffect, useState } from "react";
import { getGlobalSettings, updateGlobalSettings } from "@/admin/lib/api";
import { csvEscape } from "@/admin/lib/csv";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  useQueries,
  useEvalRuns,
  useAlertRules,
  useModelPricing,
} from "@/admin/hooks/useAdminData";
import { Download } from "lucide-react";
import { toast } from "sonner";

function downloadCsv(filename: string, rowsIn: Array<Record<string, unknown>> | unknown[]) {
  const rows = Array.isArray(rowsIn) ? (rowsIn as Array<Record<string, unknown>>) : [];
  if (!rows.length) {
    toast.error("Nothing to export");
    return;
  }
  const firstRow = rows[0] ?? {};
  const headers = Object.keys(firstRow);
  if (!headers.length) {
    toast.error("Nothing to export");
    return;
  }
  const csv = [
    headers.map(csvEscape).join(","),
    ...rows.map((r: Record<string, unknown>) => headers.map((h) => csvEscape(r?.[h])).join(",")),
  ].join("\n");
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
  toast.success(`Exported ${filename}`);
}

export default function SettingsPage() {
  const [retention, setRetention] = useState([90]);
  const [redactPii, setRedactPii] = useState(true);
  const [allowedDomains, setAllowedDomains] = useState<string>("");
  const [isSavingDomains, setIsSavingDomains] = useState(false);
  const [isSavingPrivacy, setIsSavingPrivacy] = useState(false);
  const { data: queries } = useQueries({ limit: 1000 });
  const { data: runs } = useEvalRuns();
  const { data: rules } = useAlertRules();
  const { data: pricingRows = [], isLoading: pricingLoading } = useModelPricing();

  useEffect(() => {
    getGlobalSettings()
      .then((data) => {
        if (data && Array.isArray(data.web_search_allowed_domains)) {
          setAllowedDomains(data.web_search_allowed_domains.join(", "));
        }
        if (typeof data?.telemetry_retention_days === "number") {
          setRetention([data.telemetry_retention_days]);
        }
        if (typeof data?.redact_pii === "boolean") {
          setRedactPii(data.redact_pii);
        }
      })
      .catch((err) => {
        console.error("Failed to load settings:", err);
      });
  }, []);

  const handleSavePrivacy = async () => {
    setIsSavingPrivacy(true);
    try {
      const res = await updateGlobalSettings({
        telemetry_retention_days: retention[0] ?? 90,
        redact_pii: redactPii,
      });
      if (res && res.status === "success") {
        toast.success("Retention & privacy settings saved");
      } else {
        toast.error("Failed to save retention & privacy settings");
      }
    } catch (err) {
      toast.error("Failed to save settings: " + (err as Error).message);
    } finally {
      setIsSavingPrivacy(false);
    }
  };

  const handleSaveDomains = async () => {
    setIsSavingDomains(true);
    try {
      const domainsArray = (allowedDomains || "")
        .split(",")
        .map((d) => d.trim().toLowerCase())
        .filter((d) => d.length > 0);

      const res = await updateGlobalSettings({
        web_search_allowed_domains: domainsArray,
      });

      if (res && res.status === "success") {
        if (Array.isArray(res.web_search_allowed_domains)) {
          setAllowedDomains(res.web_search_allowed_domains.join(", "));
        }
        toast.success("Web search allowed domains saved successfully!");
      } else {
        toast.error("Failed to save allowed domains");
      }
    } catch (err) {
      console.error("Failed to save domains:", err);
      toast.error("Failed to save settings: " + (err as Error).message);
    } finally {
      setIsSavingDomains(false);
    }
  };

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-2xl font-semibold">Settings</h1>
        <p className="text-sm text-muted-foreground">
          Retention, redaction, and model cost configuration.
        </p>
      </div>

      <Card>
        <CardHeader><CardTitle className="text-base">Retention &amp; privacy</CardTitle></CardHeader>
        <CardContent className="space-y-4 text-sm">
          <div>
            <div className="flex justify-between mb-2">
              <span>Telemetry retention (days)</span>
              <span className="tabular-nums font-medium">{retention?.[0] ?? 90}</span>
            </div>
            <Slider value={retention} onValueChange={setRetention} min={7} max={365} step={1} />
          </div>
          <div className="flex items-center justify-between">
            <span>PII redaction before persistence</span>
            <Switch checked={redactPii} onCheckedChange={setRedactPii} />
          </div>
          <div className="flex justify-end">
            <Button size="sm" onClick={handleSavePrivacy} disabled={isSavingPrivacy}>
              {isSavingPrivacy ? "Saving..." : "Save privacy settings"}
            </Button>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader><CardTitle className="text-base">Web Search allowed domains</CardTitle></CardHeader>
        <CardContent className="space-y-4 text-sm">
          <p className="text-xs text-muted-foreground">
            Configure comma-separated domains allowed for DuckDuckGo/SearXNG web search fallbacks.
          </p>
          <div className="flex flex-col gap-2">
            <textarea
              className="min-h-[80px] w-full rounded-md border border-input bg-transparent px-3 py-2 text-sm shadow-sm placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
              placeholder="ekam.org, theonenessmovement.org"
              value={allowedDomains}
              onChange={(e) => setAllowedDomains(e.target.value)}
            />
            <div className="flex justify-end">
              <Button size="sm" onClick={handleSaveDomains} disabled={isSavingDomains}>
                {isSavingDomains ? "Saving..." : "Save domains"}
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader><CardTitle className="text-base">Exports</CardTitle></CardHeader>
        <CardContent className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() =>
              downloadCsv(
                "queries.csv",
                (queries ?? []).map((q) => ({
                  id: q?.id,
                  created_at: q?.created_at,
                  model: q?.model,
                  prompt_tokens: q?.prompt_tokens,
                  completion_tokens: q?.completion_tokens,
                  cost: q?.cost_estimate,
                  latency_ms: q?.latency_ms,
                  status: q?.status,
                  query_text: q?.query_text,
                })),
              )
            }
          >
            <Download className="h-4 w-4" /> Queries CSV
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() =>
              downloadCsv(
                "eval_runs.csv",
                (runs ?? []).map((r) => ({ id: r?.id, ...(r?.summary ?? {}), started_at: r?.started_at })),
              )
            }
          >
            <Download className="h-4 w-4" /> Eval runs CSV
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => downloadCsv("alert_rules.csv", rules ?? [])}
          >
            <Download className="h-4 w-4" /> Alert rules CSV
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => downloadCsv("model_pricing.csv", pricingRows ?? [])}
          >
            <Download className="h-4 w-4" /> Model pricing CSV
          </Button>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Model pricing (per 1K tokens)</CardTitle>
        </CardHeader>
        <CardContent className="p-0">
          {pricingLoading ? (
            <div className="p-6 text-sm text-muted-foreground">Loading model pricing…</div>
          ) : !(pricingRows ?? []).length ? (
            <div className="p-6 text-sm text-muted-foreground">
              No model pricing rows configured in <code>model_pricing</code>.
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Model</TableHead>
                  <TableHead className="text-right">Input / 1K</TableHead>
                  <TableHead className="text-right">Output / 1K</TableHead>
                  <TableHead>Currency</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {(pricingRows ?? []).map((p) => (
                  <TableRow key={p.model}>
                    <TableCell className="font-mono text-xs">{p.model}</TableCell>
                    <TableCell className="text-right tabular-nums">
                      ${Number(p.input_per_1k ?? 0).toFixed(6)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      ${Number(p.output_per_1k ?? 0).toFixed(6)}
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {p.currency || "USD"}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
