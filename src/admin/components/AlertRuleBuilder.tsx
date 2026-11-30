import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Plus } from "lucide-react";
import type { AlertRule } from "@/admin/types";
import { upsertAlertRule } from "@/admin/lib/api";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

const METRICS: AlertRule["metric"][] = [
  "hallucination_rate",
  "p95_latency_ms",
  "error_rate",
  "cost_burn_usd",
  "retrieval_hit_rate",
];

const COMPARATORS: AlertRule["comparator"][] = [">", ">=", "<", "<="];

const EMPTY_RULE: Omit<AlertRule, "id"> & { id?: string } = {
  name: "",
  metric: "hallucination_rate",
  comparator: ">",
  threshold: 0.15,
  window_minutes: 60,
  channel: "email",
  target: "",
  active: true,
};

interface AlertRuleBuilderProps {
  initial?: AlertRule | null;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  hideTrigger?: boolean;
}

export function AlertRuleBuilder({
  initial = null,
  open: controlledOpen,
  onOpenChange,
  hideTrigger = false,
}: AlertRuleBuilderProps) {
  const qc = useQueryClient();
  const [internalOpen, setInternalOpen] = useState(false);
  const open = controlledOpen ?? internalOpen;
  const setOpen = onOpenChange ?? setInternalOpen;
  const [saving, setSaving] = useState(false);
  const [rule, setRule] = useState<Omit<AlertRule, "id"> & { id?: string }>(
    initial ? { ...initial } : { ...EMPTY_RULE },
  );

  useEffect(() => {
    if (open) {
      setRule(initial ? { ...initial } : { ...EMPTY_RULE });
    }
  }, [initial, open]);

  const handleSave = async () => {
    if (!rule.name.trim()) {
      toast.error("Name is required");
      return;
    }
    setSaving(true);
    try {
      const payload = rule.id
        ? { ...rule, name: rule.name.trim() }
        : {
            name: rule.name.trim(),
            metric: rule.metric,
            comparator: rule.comparator,
            threshold: rule.threshold,
            window_minutes: rule.window_minutes,
            channel: rule.channel,
            target: rule.target,
            active: rule.active,
          };
      await upsertAlertRule(payload);
      qc.invalidateQueries({ queryKey: ["admin", "alert-rules"] });
      toast.success(rule.id ? "Rule updated" : "Rule saved");
      setOpen(false);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save alert rule");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      {!hideTrigger && (
        <DialogTrigger asChild>
          <Button size="sm" variant="outline">
            <Plus className="h-4 w-4" />
            New rule
          </Button>
        </DialogTrigger>
      )}
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{rule.id ? "Edit alert rule" : "New alert rule"}</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <div>
            <Label className="text-xs">Name</Label>
            <Input
              value={rule.name}
              onChange={(e) => setRule({ ...rule, name: e.target.value })}
              placeholder="High hallucination rate"
            />
          </div>
          <div className="grid grid-cols-3 gap-2">
            <div>
              <Label className="text-xs">Metric</Label>
              <Select
                value={rule.metric}
                onValueChange={(v) => setRule({ ...rule, metric: v as AlertRule["metric"] })}
              >
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {METRICS.map((m) => (
                    <SelectItem key={m} value={m}>
                      {m}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div>
              <Label className="text-xs">Comparator</Label>
              <Select
                value={rule.comparator}
                onValueChange={(v) =>
                  setRule({ ...rule, comparator: v as AlertRule["comparator"] })
                }
              >
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {COMPARATORS.map((c) => (
                    <SelectItem key={c} value={c}>
                      {c}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div>
              <Label className="text-xs">Threshold</Label>
              <Input
                type="number"
                step="0.01"
                value={rule.threshold}
                onChange={(e) => setRule({ ...rule, threshold: Number(e.target.value) })}
              />
            </div>
          </div>
          <div className="grid grid-cols-3 gap-2">
            <div>
              <Label className="text-xs">Window (min)</Label>
              <Input
                type="number"
                value={rule.window_minutes}
                onChange={(e) => setRule({ ...rule, window_minutes: Number(e.target.value) })}
              />
            </div>
            <div>
              <Label className="text-xs">Channel</Label>
              <Select
                value={rule.channel}
                onValueChange={(v) => setRule({ ...rule, channel: v as AlertRule["channel"] })}
              >
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="email">email</SelectItem>
                  <SelectItem value="webhook">webhook</SelectItem>
                  <SelectItem value="slack">slack</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div>
              <Label className="text-xs">Target</Label>
              <Input
                value={rule.target}
                onChange={(e) => setRule({ ...rule, target: e.target.value })}
                placeholder="oncall@org"
              />
            </div>
          </div>
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={() => setOpen(false)} disabled={saving}>
            Cancel
          </Button>
          <Button onClick={handleSave} disabled={saving}>
            {saving ? "Saving…" : "Save rule"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
