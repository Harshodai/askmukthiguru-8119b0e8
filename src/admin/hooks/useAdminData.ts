import { useQuery } from "@tanstack/react-query";
import * as api from "@/admin/lib/api";
import { listWaitlistSubscribers } from "@/admin/lib/waitlistSubscribers";
import { useAdminFilters } from "@/admin/lib/filtersStore";
import type { QueryFilters, TimeseriesMetric, TelemetryFilters } from "@/admin/types";

const useRangeKey = () => {
  const { filters, refreshKey } = useAdminFilters();
  return [filters.from.toISOString(), filters.to.toISOString(), refreshKey] as const;
};

export function useKpis() {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "kpis", ...key],
    queryFn: () => api.getKpis({ from: filters.from, to: filters.to }),
  });
}

export function useTimeseries(metric: TimeseriesMetric, buckets = 24) {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "ts", metric, buckets, ...key],
    queryFn: () =>
      api.getTimeseries({ metric, from: filters.from, to: filters.to, buckets }),
  });
}

export function useQueries(extra: Omit<QueryFilters, "from" | "to"> = {}) {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "queries", JSON.stringify(extra), ...key],
    queryFn: () =>
      api.listQueries({ from: filters.from, to: filters.to, ...extra }),
  });
}

export function useQueryTrace(queryId: string | null) {
  return useQuery({
    queryKey: ["admin", "trace", queryId],
    queryFn: () => (queryId ? api.getQueryTrace(queryId) : Promise.resolve(null)),
    enabled: !!queryId,
  });
}

export function usePromptVersions() {
  return useQuery({
    queryKey: ["admin", "prompts"],
    queryFn: api.listPromptVersions,
  });
}

export function useFeedback(limit = 100) {
  return useQuery({
    queryKey: ["admin", "feedback", limit],
    queryFn: () => api.listFeedback(limit),
  });
}

export function useClipReports(limit: number, offset: number) {
  return useQuery({
    queryKey: ["admin", "clip-reports", limit, offset],
    queryFn: () => api.listClipReports(limit, offset),
    placeholderData: (prev) => prev,
  });
}

export function useModels() {
  return useQuery({ queryKey: ["admin", "models"], queryFn: api.listModels });
}

export function useTriggers() {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "triggers", ...key],
    queryFn: () => api.listTriggers({ from: filters.from, to: filters.to }),
  });
}

export function useSafetyEvents() {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "safety", ...key],
    queryFn: () => api.listSafetyEvents({ from: filters.from, to: filters.to }),
  });
}

export function useTopics() {
  return useQuery({ queryKey: ["admin", "topics"], queryFn: api.listTopicClusters });
}

export function useRetrievalHealth() {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "retr-health", ...key],
    queryFn: () => api.getRetrievalHealth({ from: filters.from, to: filters.to }),
  });
}

export function useQuality() {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "quality", ...key],
    queryFn: () => api.getQualityData({ from: filters.from, to: filters.to }),
  });
}

export function useEvalRuns() {
  return useQuery({ queryKey: ["admin", "eval-runs"], queryFn: api.listEvalRuns });
}

export function useGoldenQuestions() {
  return useQuery({ queryKey: ["admin", "golden"], queryFn: api.listGoldenQuestions });
}

export function useIngestionRuns() {
  return useQuery({ queryKey: ["admin", "ingestion"], queryFn: api.listIngestionRuns });
}

export function useIngestJobs(limit = 100) {
  return useQuery({
    queryKey: ["admin", "ingest-jobs", limit],
    queryFn: () => api.listIngestJobs(limit),
  });
}

export function useCostBreakdown(tenantId?: string) {
  return useQuery({
    queryKey: ["admin", "cost-breakdown", tenantId ?? "all"],
    queryFn: () => api.fetchCostBreakdown(tenantId),
    refetchInterval: 60_000,
  });
}

export function useAlertRules() {
  return useQuery({ queryKey: ["admin", "alert-rules"], queryFn: api.listAlertRules });
}

export function useAlertEvents() {
  return useQuery({ queryKey: ["admin", "alert-events"], queryFn: api.listAlertEvents });
}

export function useAnnotations() {
  return useQuery({ queryKey: ["admin", "annotations"], queryFn: api.listAnnotations });
}

export function useAdmins() {
  return useQuery({ queryKey: ["admin", "admins"], queryFn: api.listAdmins });
}

export function useWaitlistSubscribers(limit = 200) {
  return useQuery({
    queryKey: ["admin", "waitlist-subscribers", limit],
    queryFn: () => listWaitlistSubscribers(limit),
  });
}

export function useModelPricing() {
  return useQuery({ queryKey: ["admin", "model-pricing"], queryFn: api.listModelPricing });
}

export function useTopFailures(limit = 8) {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "top-failures", limit, ...key],
    queryFn: () => api.getTopFailures({ from: filters.from, to: filters.to }, limit),
  });
}

export function useRagasHeatmap(buckets = 8) {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "ragas-heat", buckets, ...key],
    queryFn: () => api.getRagasHeatmap({ from: filters.from, to: filters.to }, buckets),
  });
}

export function useTriggerTrend(buckets = 14) {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "trigger-trend", buckets, ...key],
    queryFn: () => api.getTriggerTrend({ from: filters.from, to: filters.to }, buckets),
  });
}

export function useSimilarityTrend(buckets = 14) {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "sim-trend", buckets, ...key],
    queryFn: () => api.getSimilarityTrend({ from: filters.from, to: filters.to }, buckets),
  });
}

export function useDeadDocs() {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "dead-docs", ...key],
    queryFn: () => api.getDeadDocs({ from: filters.from, to: filters.to }),
  });
}

export function useEmptyRetrievals(limit = 20) {
  const { filters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "empty-retr", limit, ...key],
    queryFn: () => api.getEmptyRetrievals({ from: filters.from, to: filters.to }, limit),
  });
}

export function useIngestionHealth() {
  return useQuery({ queryKey: ["admin", "ingest-health"], queryFn: api.getIngestionHealth });
}

export function useDataStores() {
  return useQuery({ queryKey: ["admin", "data-stores"], queryFn: api.getDataStores });
}

export function usePromptMetrics() {
  return useQuery({ queryKey: ["admin", "prompt-metrics"], queryFn: api.getPromptMetricsByVersion });
}

export function useLiveFeed(enabled: boolean) {
  return useQuery({
    queryKey: ["admin", "live-feed"],
    queryFn: api.pollLiveFeed,
    refetchInterval: enabled ? 3000 : false,
    enabled,
  });
}

export function useTelemetryEvents(filters: Omit<TelemetryFilters, "from" | "to"> = {}) {
  const { filters: globalFilters } = useAdminFilters();
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "telemetry", JSON.stringify(filters), ...key],
    queryFn: () =>
      api.listTelemetryEvents({ from: globalFilters.from, to: globalFilters.to, ...filters }),
  });
}

export function useRagFlowGraph(strategy: string) {
  const key = useRangeKey();
  return useQuery({
    queryKey: ["admin", "rag-flow-graph", strategy, ...key],
    queryFn: () => api.getRagFlowGraph(strategy),
  });
}

export function useOperationsSnapshot() {
  return useQuery({
    queryKey: ["admin", "operations-snapshot"],
    queryFn: api.getOperationsSnapshot,
    refetchInterval: 30_000,
  });
}

export function useRoutingDistribution(hours: number) {
  return useQuery({ queryKey: ["admin", "routing", "distribution", hours], queryFn: () => api.getRoutingDistribution(hours) });
}

export function useRoutingTiers(hours: number) {
  return useQuery({ queryKey: ["admin", "routing", "tiers", hours], queryFn: () => api.getRoutingTiers(hours) });
}

export function useRoutingTimeseries(hours: number, bucketMinutes: number = 60) {
  return useQuery({ queryKey: ["admin", "routing", "timeseries", hours, bucketMinutes], queryFn: () => api.getRoutingTimeseries(hours, bucketMinutes) });
}

export function useRoutingLayers(hours: number) {
  return useQuery({ queryKey: ["admin", "routing", "layers", hours], queryFn: () => api.getRoutingLayers(hours) });
}

export function useRoutingConfidence(hours: number) {
  return useQuery({ queryKey: ["admin", "routing", "confidence", hours], queryFn: () => api.getRoutingConfidence(hours) });
}

export function useObservabilitySummary() {
  return useQuery({
    queryKey: ["admin", "observability-summary"],
    queryFn: api.fetchObservabilitySummary,
    refetchInterval: 30_000,
  });
}

export function useCorpusProvenance(pointId: string | null) {
  return useQuery({
    queryKey: ["admin", "corpus", "provenance", pointId],
    queryFn: () => (pointId ? api.getCorpusProvenance(pointId) : Promise.reject(new Error("No point ID"))),
    enabled: Boolean(pointId),
    staleTime: 60_000,
  });
}

export function useQdrantHealth() {
  return useQuery({
    queryKey: ["admin", "qdrant", "health"],
    queryFn: api.getQdrantHealth,
    refetchInterval: 30_000,
  });
}
