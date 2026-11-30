import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useTriggers, useTriggerTrend } from "@/admin/hooks/useAdminData";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  ResponsiveContainer,
  BarChart,
  Bar,
  XAxis,
  YAxis,
  Tooltip,
  CartesianGrid,
  AreaChart,
  Area,
  Legend,
} from "recharts";
import { useMemo } from "react";
import { fmtInt } from "@/admin/lib/formatters";
import { Link } from "react-router-dom";
import { format } from "date-fns";
import { EmptyState } from "@/admin/components/EmptyState";
import { AlertCircle, RefreshCw } from "lucide-react";

const TRIGGER_COLORS: Record<string, string> = {
  serene_mind: "hsl(var(--primary))",
  DISTRESS: "hsl(var(--destructive))",
  fallback: "hsl(var(--muted-foreground))",
  safety: "#f97316",
  meditation: "hsl(var(--secondary))",
  youtube_link: "hsl(var(--accent))",
  guru_handoff: "hsl(var(--prana-blue))",
};

const safeFormatBucket = (bucket?: string | null): string => {
  if (!bucket) return '—';
  try {
    const d = new Date(bucket);
    if (isNaN(d.getTime())) return String(bucket);
    return format(d, "MMM d");
  } catch {
    return String(bucket);
  }
};

export default function TriggersPage() {
  const { data: triggers, isLoading: triggersLoading, isError: triggersError, refetch: refetchTriggers } = useTriggers();
  const { data: trend, isLoading: trendLoading, isError: trendError, refetch: refetchTrend } = useTriggerTrend(14);

  const counts = useMemo(() => {
    const map = new Map<string, number>();
    (triggers ?? []).forEach((t) => {
      if (t?.trigger_name) {
        map.set(t.trigger_name, (map.get(t.trigger_name) ?? 0) + 1);
      }
    });
    return Array.from(map.entries()).map(([name, count]) => ({ name, count }));
  }, [triggers]);

  const trendData = useMemo(() => {
    return (trend ?? []).map((p) => ({
      ...p,
      label: safeFormatBucket(p?.bucket),
    }));
  }, [trend]);

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-2xl font-semibold">Triggers</h1>
        <p className="text-sm text-muted-foreground">
          Special flows fired during chat — Serene Mind, fallbacks, handoffs.
        </p>
      </div>

      <div className="grid md:grid-cols-2 gap-4">
        <Card>
          <CardHeader><CardTitle className="text-base">By type (window)</CardTitle></CardHeader>
          <CardContent>
            {triggersLoading ? (
              <div className="h-[240px] flex items-center justify-center text-sm text-muted-foreground gap-2">
                <RefreshCw className="w-4 h-4 animate-spin" />
                Loading…
              </div>
            ) : triggersError ? (
              <div className="h-[240px] flex flex-col items-center justify-center gap-2 text-sm text-destructive">
                <AlertCircle className="w-6 h-6" />
                <p>Failed to load trigger statistics</p>
                <Button variant="outline" size="sm" onClick={() => void refetchTriggers()}>Retry</Button>
              </div>
            ) : counts.length === 0 ? (
              <EmptyState title="No triggers fired in this window" />
            ) : (
              <ResponsiveContainer width="100%" height={240}>
                <BarChart data={counts}>
                  <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="3 3" />
                  <XAxis dataKey="name" tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }} />
                  <YAxis tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }} />
                  <Tooltip
                    contentStyle={{
                      background: "hsl(var(--popover))",
                      border: "1px solid hsl(var(--border))",
                      borderRadius: 8,
                      fontSize: 12,
                    }}
                  />
                  <Bar dataKey="count" fill="hsl(var(--primary))" radius={[6, 6, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle className="text-base">Distress &amp; Serene Mind highlight</CardTitle></CardHeader>
          <CardContent className="space-y-3">
            <div className="flex items-center gap-3">
              <Badge className="text-lg px-3 py-1">
                {triggersLoading
                  ? "…"
                  : fmtInt(
                      (triggers ?? []).filter(
                        (t) => t?.trigger_name === "DISTRESS" || t?.trigger_name === "serene_mind",
                      ).length,
                    )}
              </Badge>
              <div className="text-sm text-muted-foreground flex-1">
                Combined distress &amp; Serene Mind meditation triggers in the selected window.
              </div>
            </div>
            <div className="flex flex-wrap gap-2 text-xs text-muted-foreground">
              <Badge variant="destructive">
                DISTRESS: {triggersLoading ? "…" : fmtInt((triggers ?? []).filter((t) => t?.trigger_name === "DISTRESS").length)}
              </Badge>
              <Badge variant="secondary">
                serene_mind: {triggersLoading ? "…" : fmtInt((triggers ?? []).filter((t) => t?.trigger_name === "serene_mind").length)}
              </Badge>
            </div>
            <Button asChild size="sm" variant="outline">
              <Link to="/admin/queries?search=anxious">View related queries →</Link>
            </Button>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader><CardTitle className="text-base">14-day stacked trend</CardTitle></CardHeader>
        <CardContent>
          {trendLoading ? (
            <div className="h-[300px] flex items-center justify-center text-sm text-muted-foreground gap-2">
              <RefreshCw className="w-4 h-4 animate-spin" />
              Loading…
            </div>
          ) : trendError ? (
            <div className="h-[300px] flex flex-col items-center justify-center gap-2 text-sm text-destructive">
              <AlertCircle className="w-6 h-6" />
              <p>Failed to load trigger trend</p>
              <Button variant="outline" size="sm" onClick={() => void refetchTrend()}>Retry</Button>
            </div>
          ) : trendData.length === 0 ? (
            <EmptyState title="No trigger trend data for this window" />
          ) : (
            <ResponsiveContainer width="100%" height={300}>
              <AreaChart data={trendData}>
                <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="3 3" />
                <XAxis dataKey="label" tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }} />
                <YAxis tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }} />
                <Tooltip
                  contentStyle={{
                    background: "hsl(var(--popover))",
                    border: "1px solid hsl(var(--border))",
                    borderRadius: 8,
                    fontSize: 12,
                  }}
                />
                <Legend wrapperStyle={{ fontSize: 11 }} />
                {Object.keys(TRIGGER_COLORS).map((k) => (
                  <Area
                    key={k}
                    type="monotone"
                    dataKey={k}
                    stackId="1"
                    stroke={TRIGGER_COLORS[k]}
                    fill={TRIGGER_COLORS[k]}
                    fillOpacity={0.55}
                  />
                ))}
              </AreaChart>
            </ResponsiveContainer>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

