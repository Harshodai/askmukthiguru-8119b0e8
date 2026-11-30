import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { CostBreakdown } from "@/admin/types";
import { fmtInt, fmtUsd } from "@/admin/lib/formatters";
import { Coins } from "lucide-react";

interface CostBudgetCardProps {
  cost: CostBreakdown | null | undefined;
  title?: string;
}

export function CostBudgetCard({
  cost,
  title = "Token Burn, USD Cost & OpenRouter Budget",
}: CostBudgetCardProps) {
  if (!cost) return null;

  const modelRows = Object.entries(cost.by_model ?? {}).sort(
    (a, b) => (b[1]?.cost_usd ?? 0) - (a[1]?.cost_usd ?? 0),
  );

  const fmtBudgetPair = (remaining?: number | null, cap?: number | null) => {
    if (remaining == null) return "Unavailable";
    if (cap != null && cap > 0) return `${fmtUsd(remaining)} / ${fmtUsd(cap)}`;
    return fmtUsd(remaining);
  };

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base flex items-center gap-2">
          <Coins className="h-4 w-4 text-primary" />
          {title}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-sm">
          <div className="rounded-lg border border-border p-3">
            <div className="text-xs text-muted-foreground">Actual Tokens Burned</div>
            <div className="text-lg font-bold tabular-nums mt-0.5">
              {fmtInt(cost.total_tokens ?? 0)}
            </div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              {fmtInt(cost.total_tokens_in ?? 0)} in · {fmtInt(cost.total_tokens_out ?? 0)} out
            </div>
          </div>
          <div className="rounded-lg border border-border p-3">
            <div className="text-xs text-muted-foreground">Actual USD Cost (30d)</div>
            <div className="text-lg font-bold tabular-nums mt-0.5">
              {fmtUsd(cost.total_usd ?? 0)}
            </div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              {fmtInt(cost.unique_users ?? 0)} users · {fmtInt(cost.unique_sessions ?? 0)} sessions
            </div>
          </div>
          <div className="rounded-lg border border-border p-3">
            <div className="text-xs text-muted-foreground">Daily OpenRouter Remaining</div>
            <div className="text-lg font-bold tabular-nums mt-0.5">
              {fmtBudgetPair(cost.daily_remaining_usd, cost.daily_budget_usd)}
            </div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              {cost.daily_spent_usd != null ? `Spent ${fmtUsd(cost.daily_spent_usd)} today` : "Ledger unavailable"}
            </div>
          </div>
          <div className="rounded-lg border border-border p-3">
            <div className="text-xs text-muted-foreground">Monthly OpenRouter Remaining</div>
            <div className="text-lg font-bold tabular-nums mt-0.5">
              {fmtBudgetPair(cost.monthly_remaining_usd, cost.monthly_budget_usd)}
            </div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              {cost.monthly_spent_usd != null ? `Spent ${fmtUsd(cost.monthly_spent_usd)} this month` : "Ledger unavailable"}
            </div>
          </div>
        </div>

        {modelRows.length > 0 && (
          <div className="overflow-x-auto border rounded-md">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Model</TableHead>
                  <TableHead className="text-right">Calls</TableHead>
                  <TableHead className="text-right">Tokens In</TableHead>
                  <TableHead className="text-right">Tokens Out</TableHead>
                  <TableHead className="text-right">Cost (USD)</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {modelRows.map(([model, stats]) => (
                  <TableRow key={model}>
                    <TableCell className="font-mono text-xs">{model}</TableCell>
                    <TableCell className="text-right tabular-nums text-xs">
                      {fmtInt(stats?.calls ?? stats?.requests ?? stats?.count ?? 0)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums text-xs">
                      {fmtInt(stats?.tokens_in ?? 0)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums text-xs">
                      {fmtInt(stats?.tokens_out ?? 0)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums text-xs font-medium">
                      {fmtUsd(stats?.cost_usd ?? 0)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
