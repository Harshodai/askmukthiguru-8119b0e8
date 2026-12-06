import { supabase } from '@/integrations/supabase/client';
import type {
  KpiSnapshot,
  OperationsSnapshot,
  QueryFilters,
  ChatTrace,
  QueryTrace,
  PromptVersion,
  TriggerEvent,
  SafetyEvent,
  TopicCluster,
  RetrievalHealth,
  TimeseriesMetric,
  DataPoint,
  QualityData,
  IngestionHealth,
  DataStoreInfo,
  ChatQuery as _ChatQueryUnused2,
  TelemetryEvent,
  TelemetryFilters,
  TelemetryResponse,
  QueueResponse,
  ChatQuery,
  AlertRule,
  GoldenQuestion,
  AppLog,
  AttributionQueueItem,
  AttributionVideoDetail,
  AttributionTriagePayload,
  VideoReviewList,
  VideoReviewFilters,
  VideoReviewRow,
  VideoAuditEntry,
  VideoDecisionPayload,
  VideoHumanDecision,
  CorpusProvenance,
  QdrantIndexHealth,
  QdrantOptimizeResult,
  CostBreakdown,
  IngestJobRow,
  GovernedOkfReview,
  CorpusSyncOutboxRow,
} from '@/admin/types';
import * as db from './mockData';

import { BACKEND_URL } from '@/lib/backendUrl';

/* ── Explicit NODE_ENV check for mock-data guard ─────────────────────────── */
const ALLOW_MOCK = import.meta.env.DEV && import.meta.env.VITE_ALLOW_MOCK === 'true';

/* ── Runtime invariant: mock fallback must never fire outside dev ─────────── */
function guardMock(label: string): void {
  if (!import.meta.env.DEV) {
    console.error(`[api] CRITICAL: mock fallback attempted in production for ${label}`);
    throw new Error(`Mock data is disabled in production (${label})`);
  }
}

/* ── Auth helper ─────────────────────────────────────────────────────────── */
// T defaults to `any` so untyped callers keep the pre-generic behaviour (response.json() was `any`).
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export async function fetchWithAuth<T = any>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetchWithAuthResponse(path, options);
  return (await response.json()) as T;
}

export async function fetchWithAuthResponse(path: string, options: RequestInit = {}): Promise<Response> {
  let { data: { session } } = await supabase.auth.getSession();
  if (session && session.expires_at && session.expires_at * 1000 < Date.now() + 60000) {
    try {
      const { data: refreshed } = await supabase.auth.refreshSession();
      if (refreshed?.session) {
        session = refreshed.session;
      }
    } catch {
      // Continue with current session if refresh fails
    }
  }
  const token = session?.access_token;

  const response = await fetch(`${BACKEND_URL}${path}`, {
    ...options,
    signal: options.signal ?? AbortSignal.timeout(10000),
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...options.headers,
    },
  });

  if (!response.ok) {
    let message: string;
    if (response.status === 401 || response.status === 403) {
      message = response.status === 401
        ? 'Session expired. Please sign in again.'
        : 'Admin access denied. Verify your role and MFA.';
    } else {
      let detail = '';
      try {
        const payload = (await response.clone().json()) as { detail?: unknown; message?: unknown };
        if (typeof payload.detail === 'string') detail = payload.detail;
        else if (typeof payload.message === 'string') detail = payload.message;
      } catch {
        // Keep the status fallback for non-JSON proxy/server responses.
      }
      message = detail || `API error: ${response.status} ${response.statusText}`;
    }
    const error = new Error(message) as Error & { status?: number };
    error.status = response.status;
    throw error;
  }

  return response;
}

/* ── Wisdom Tips (teachings shown while answers generate) ────────────────── */
export interface WisdomTipDto {
  id: string;
  text: string;
  source: string;
  teacher: string;
  category?: string;
}

export interface WisdomTipsPayload {
  tips: WisdomTipDto[];
  generated_at: string;
  expires_at: string;
}

export async function getWisdomTips(): Promise<WisdomTipsPayload> {
  const response = await fetch(`${BACKEND_URL}/api/teachings/tips`);
  if (!response.ok) throw new Error(`API error: ${response.status}`);
  return response.json();
}

export async function regenerateWisdomTips(): Promise<WisdomTipsPayload> {
  return fetchWithAuth('/api/admin/teachings/regenerate', { method: 'POST' });
}

export async function getCuratedTeachings(): Promise<WisdomTipDto[]> {
  return fetchWithAuth('/api/admin/teachings/curated');
}

export async function addCuratedTeaching(data: {
  text: string;
  teacher?: string;
  source?: string;
  category?: string;
}): Promise<WisdomTipDto> {
  return fetchWithAuth('/api/admin/teachings/curated', {
    method: 'POST',
    body: JSON.stringify(data),
  });
}

export async function deleteCuratedTeaching(id: string): Promise<{ ok: boolean }> {
  return fetchWithAuth(`/api/admin/teachings/curated/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
}

/* ── Helper: backend-first with dev-only mock fallback ───────────────────── */
function withDevFallback<T>(
  label: string,
  backendFn: () => Promise<T>,
  mockFn: () => T | Promise<T>,
): Promise<T> {
  return backendFn().catch((err) => {
    if (ALLOW_MOCK) {
      console.warn(`[api] ${label} backend failed, using DEV mock fallback`);
      guardMock(label);
      return Promise.resolve(mockFn());
    }
    throw err;
  });
}



// ── KPIs ────────────────────────────────────────────────────────────────────
export async function getOperationsSnapshot(): Promise<OperationsSnapshot> {
  return await fetchWithAuth("/api/admin/operations/snapshot");
}


export async function getKpis(filters: QueryFilters): Promise<KpiSnapshot> {
  return withDevFallback(
    'getKpis',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
      });
      return await fetchWithAuth(`/api/admin/kpis?${params}`);
    },
    () => db.getKpis({ from: filters.from, to: filters.to }),
  );
}

// ── Queries & Traces ────────────────────────────────────────────────────────
export async function listQueries(
  filters: QueryFilters & { limit?: number; offset?: number },
): Promise<ChatTrace[]> {
  return withDevFallback(
    'listQueries',
    async () => {
      const params = new URLSearchParams({ limit: String(filters.limit || 50) });
      if (filters.search) params.set('search', filters.search);
      if (filters.promptVersionId) params.set('prompt_version_id', filters.promptVersionId);
      if (filters.model) params.set('model', filters.model);
      if (filters.minJudgeScore != null) params.set('min_judge_score', String(filters.minJudgeScore));
      if (filters.from) params.set('from_date', filters.from.toISOString());
      if (filters.to) params.set('to_date', filters.to.toISOString());
      return await fetchWithAuth(`/api/admin/traces?${params}`);
    },
    () => db.listQueries(filters) as Promise<ChatTrace[]>,
  );
}

export async function getQueryTrace(id: string): Promise<QueryTrace> {
  return withDevFallback(
    'getQueryTrace',
    async () => {
      return await fetchWithAuth(`/api/admin/traces/${id}`);
    },
    async () => {
      const trace = await db.getQueryTrace(id);
      if (!trace) throw new Error(`Trace ${id} not found in mock data`);
      return trace;
    },
  );
}

// ── Feedback ────────────────────────────────────────────────────────────────
export interface AdminFeedbackEntry {
  id: string;
  user_id: string | null;
  rating: number;
  query_text: string;
  answer_text: string;
  feedback_text: string;
  comment: string | null;
  metadata_json: Record<string, unknown> | null;
  created_at: string | null;
}

export async function listFeedback(limit = 100): Promise<AdminFeedbackEntry[]> {
  return fetchWithAuth(`/api/admin/feedback?limit=${limit}`);
}

// ── Faculty clip-quality reports (superuser-gated, server-paginated) ───────
// Backend GET /api/feedback/clip-reports supports limit/offset (Slice B) and
// serves question/reason/reporter HTML-escaped. Rows may contain reporter
// PII — render as plain text only, never via innerHTML.
export interface ClipReport {
  ts: string;
  served_point_id: string;
  video_id?: string;
  question: string;
  reason: string;
  reporter: string;
  reporter_user_id: string;
}

export async function listClipReports(
  limit = 50,
  offset = 0,
): Promise<ClipReport[]> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  return fetchWithAuth(`/api/feedback/clip-reports?${params}`);
}

// ── Prompt Versions ─────────────────────────────────────────────────────────
export async function listPromptVersions(): Promise<PromptVersion[]> {
  return withDevFallback(
    'listPromptVersions',
    () => fetchWithAuth('/api/admin/prompts'),
    () => db.listPromptVersions(),
  );
}

// ── Models ─────────────────────────────────────────────────────────────────
export async function listModels(): Promise<string[]> {
  return withDevFallback(
    'listModels',
    () => fetchWithAuth('/api/admin/models'),
    async () => (await db.listModelPricing()).map(({ model }) => model),
  );
}

// ── Timeseries ──────────────────────────────────────────────────────────────
export async function getTimeseries(options: {
  metric: TimeseriesMetric;
  from: Date;
  to: Date;
  buckets: number;
}): Promise<DataPoint[]> {
  return withDevFallback(
    'getTimeseries',
    async () => {
      const params = new URLSearchParams({
        metric: options.metric,
        from_date: options.from.toISOString(),
        to_date: options.to.toISOString(),
        buckets: String(options.buckets),
      });
      return await fetchWithAuth(`/api/admin/timeseries?${params}`);
    },
    () => db.getTimeseries(options),
  );
}

// ── Triggers ────────────────────────────────────────────────────────────────
export async function listTriggers(filters: QueryFilters): Promise<TriggerEvent[]> {
  return withDevFallback(
    'listTriggers',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
      });
      return await fetchWithAuth(`/api/admin/triggers?${params}`);
    },
    () => db.listTriggerEvents(),
  );
}

// ── Safety Events ───────────────────────────────────────────────────────────
export async function listSafetyEvents(filters: QueryFilters): Promise<SafetyEvent[]> {
  return withDevFallback(
    'listSafetyEvents',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
      });
      return await fetchWithAuth(`/api/admin/safety-events?${params}`);
    },
    () => db.listSafetyEvents({ from: filters.from, to: filters.to }),
  );
}

// ── Topics ──────────────────────────────────────────────────────────────────
export async function listTopicClusters(): Promise<TopicCluster[]> {
  return withDevFallback(
    'listTopicClusters',
    () => fetchWithAuth('/api/admin/topic-clusters'),
    () => db.listTopicClusters() as Promise<TopicCluster[]>,
  );
}

// ── Retrieval Health ────────────────────────────────────────────────────────
export async function getRetrievalHealth(filters: QueryFilters): Promise<RetrievalHealth> {
  return withDevFallback(
    'getRetrievalHealth',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
      });
      return await fetchWithAuth(`/api/admin/retrieval-health?${params}`);
    },
    async () => {
      const data = await db.getRetrievalHealth({ from: filters.from, to: filters.to });
      return {
        total_retrievals: 0,
        avg_precision: 0.85,
        avg_recall: 0.78,
        hit_rate: 0.92,
        empty_retrievals: 0,
        avg_top_score: 0.86,
        miss_rate: 0.08,
        avg_chunks_per_query: 3.5,
        top_missing_topics: [],
        sources: [],
        ...data,
      };
    },
  );
}

// ── Quality Data ────────────────────────────────────────────────────────────
export async function getQualityData(filters: QueryFilters): Promise<QualityData> {
  return withDevFallback(
    'getQualityData',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
      });
      return await fetchWithAuth(`/api/admin/quality-data?${params}`);
    },
    async () => {
      const data = await db.getQualityData({ from: filters.from, to: filters.to });
      return {
        faithfulness: 0.92,
        relevancy: 0.88,
        safety_score: 0.99,
        manual_review_score: 0.85,
        disagreements: [],
        low_confidence: [],
        abstentions: {
          crisis_redirect: 14,
          serving_contract_violation: 3,
          unverified_speaker: 19,
          empty_retrieval: 8,
          total: 44,
        },
        ...data,
      };
    },
  );
}

// ── Eval Runs ───────────────────────────────────────────────────────────────
export async function listEvalRuns() {
  return withDevFallback(
    'listEvalRuns',
    () => fetchWithAuth('/api/admin/eval-runs'),
    () => db.listEvalRuns(),
  );
}

// ── Golden Questions ────────────────────────────────────────────────────────
export async function listGoldenQuestions() {
  return withDevFallback(
    'listGoldenQuestions',
    () => fetchWithAuth('/api/admin/golden-questions'),
    () => db.listGoldenQuestions(),
  );
}

// ── Ingestion Runs & Jobs ───────────────────────────────────────────────────
export async function listIngestionRuns() {
  return withDevFallback(
    'listIngestionRuns',
    () => fetchWithAuth('/api/admin/ingestion-runs'),
    () => db.listIngestionRuns(),
  );
}

export async function listIngestJobs(limit = 100): Promise<IngestJobRow[]> {
  return withDevFallback(
    'listIngestJobs',
    () => fetchWithAuth(`/api/admin/ingest-jobs?limit=${limit}`),
    () => Promise.resolve([]),
  );
}

// ── Alert Rules & Events ──────────────────────────────────────────────────────
export async function listAlertRules() {
  return withDevFallback(
    'listAlertRules',
    () => fetchWithAuth('/api/admin/alert-rules'),
    () => db.listAlertRules(),
  );
}

export async function listAlertEvents() {
  return withDevFallback(
    'listAlertEvents',
    () => fetchWithAuth('/api/admin/alert-events'),
    () => db.listAlertEvents(),
  );
}

// ── Annotations ─────────────────────────────────────────────────────────────
export async function listAnnotations() {
  return withDevFallback(
    'listAnnotations',
    () => fetchWithAuth('/api/admin/annotations'),
    () => db.listAnnotations(),
  );
}

export async function createAnnotation(payload: {
  response_id?: string;
  query_id?: string;
  label: 'good' | 'bad' | 'needs_review';
  notes: string;
  promoted_to_golden?: boolean;
}): Promise<{ ok: boolean; annotation: import('@/admin/types').Annotation }> {
  return fetchWithAuth('/api/admin/annotations', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

// ── Admins ────────────────────────────────────────────────────────────────────
export async function listAdmins() {
  return withDevFallback(
    'listAdmins',
    () => fetchWithAuth('/api/admin/admins'),
    () => db.listAdmins(),
  );
}

// ── Model Pricing ───────────────────────────────────────────────────────────
export async function listModelPricing() {
  return withDevFallback(
    'listModelPricing',
    () => fetchWithAuth('/api/admin/model-pricing'),
    () => db.listModelPricing(),
  );
}

// ── Top Failures ──────────────────────────────────────────────────────────────
export async function getTopFailures(filters: QueryFilters, limit: number) {
  return withDevFallback(
    'getTopFailures',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
        limit: String(limit),
      });
      return await fetchWithAuth(`/api/admin/top-failures?${params}`);
    },
    () => Promise.resolve([]),
  );
}

// ── RAGAS Heatmap ───────────────────────────────────────────────────────────
export async function getRagasHeatmap(filters: QueryFilters, buckets: number) {
  return withDevFallback(
    'getRagasHeatmap',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
        buckets: String(buckets),
      });
      return await fetchWithAuth(`/api/admin/ragas-heatmap?${params}`);
    },
    () => db.getRagasHeatmap({ from: filters.from, to: filters.to }, buckets),
  );
}

// ── Trigger Trend ───────────────────────────────────────────────────────────
export async function getTriggerTrend(filters: QueryFilters, buckets: number) {
  return withDevFallback(
    'getTriggerTrend',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
        buckets: String(buckets),
      });
      return await fetchWithAuth(`/api/admin/trigger-trend?${params}`);
    },
    () => db.getTriggerTrend({ from: filters.from, to: filters.to }, buckets),
  );
}

// ── Similarity Trend ────────────────────────────────────────────────────────
export async function getSimilarityTrend(filters: QueryFilters, buckets: number) {
  return withDevFallback(
    'getSimilarityTrend',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
        buckets: String(buckets),
      });
      return await fetchWithAuth(`/api/admin/similarity-trend?${params}`);
    },
    () => db.getSimilarityTrend({ from: filters.from, to: filters.to }, buckets),
  );
}

// ── Dead Docs ─────────────────────────────────────────────────────────────────
export async function getDeadDocs(filters: QueryFilters) {
  return withDevFallback(
    'getDeadDocs',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
      });
      return await fetchWithAuth(`/api/admin/dead-docs?${params}`);
    },
    () => db.getDeadDocs({ from: filters.from, to: filters.to }),
  );
}

// ── Empty Retrievals ────────────────────────────────────────────────────────
export async function getEmptyRetrievals(filters: QueryFilters, limit: number) {
  return withDevFallback(
    'getEmptyRetrievals',
    async () => {
      const params = new URLSearchParams({
        from_date: (filters.from ?? new Date(0)).toISOString(),
        to_date: (filters.to ?? new Date()).toISOString(),
        limit: String(limit),
      });
      return await fetchWithAuth(`/api/admin/empty-retrievals?${params}`);
    },
    () => db.getEmptyRetrievals({ from: filters.from, to: filters.to }, limit),
  );
}

// ── Ingestion Health ──────────────────────────────────────────────────────────
export async function getIngestionHealth(): Promise<IngestionHealth> {
  return withDevFallback(
    'getIngestionHealth',
    () => fetchWithAuth('/api/admin/ingestion-health'),
    async () => {
      const data = await db.getIngestionHealth();
      if (data) return data;
      return {
        status: 'healthy',
        last_run: new Date().toISOString(),
        indexed_docs: 0,
        failed_docs: 0,
        total_runs: 0,
        ok: 0,
        partial: 0,
        failed: 0,
        total_chunks: 0,
      };
    },
  );
}

// ── Data Stores (Qdrant / Neo4j / LightRAG) ──────────────────────────────────
export async function getDataStores(): Promise<DataStoreInfo> {
  return withDevFallback(
    'getDataStores',
    () => fetchWithAuth('/api/admin/data-stores'),
    async () => ({
      qdrant: { error: 'No mock data available' },
      neo4j: { error: 'No mock data available', nodes_by_label: {}, total_nodes: 0, relationships_by_type: {}, total_relationships: 0 },
      lightrag: { error: 'No mock data available' },
    }),
  );
}

// ── Prompt Metrics ────────────────────────────────────────────────────────────
export async function getPromptMetricsByVersion() {
  return withDevFallback(
    'getPromptMetricsByVersion',
    () => fetchWithAuth('/api/admin/prompt-metrics'),
    () => db.getPromptMetricsByVersion(),
  );
}

// ── Live Feed ─────────────────────────────────────────────────────────────────
export async function pollLiveFeed(): Promise<ChatTrace[]> {
  return withDevFallback(
    'pollLiveFeed',
    () => fetchWithAuth('/api/admin/live-feed'),
    () => db.pollLiveFeed() as Promise<ChatTrace[]>,
  );
}

// ── Ingestion Submit (backend API / full pipeline) ─────────────────────────
export async function submitIngestion(url: string, maxAccuracy: boolean = false) {
  return fetchWithAuth('/api/ingest', {
    method: 'POST',
    body: JSON.stringify({ url, max_accuracy: maxAccuracy, tags: ['general'] }),
  });
}

export async function getIngestionStatus() {
  return fetchWithAuth('/api/ingest/status');
}

// Multipart upload — bypasses fetchWithAuth's forced JSON content-type so the
// browser can set the multipart boundary itself.
export async function uploadDocument(file: File, maxAccuracy: boolean = false) {
  const { data: { session } } = await supabase.auth.getSession();
  const token = session?.access_token;

  const formData = new FormData();
  formData.append('file', file);
  formData.append('max_accuracy', String(maxAccuracy));
  formData.append('tags', 'general');

  const response = await fetch(`${BACKEND_URL}/api/ingest/upload`, {
    method: 'POST',
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: formData,
  });

  if (!response.ok) {
    if (response.status === 401 || response.status === 403) {
      throw new Error(response.status === 401 ? 'Session expired. Please sign in again.' : 'Admin access denied. Verify your role and MFA.');
    }
    const detail = await response.json().catch(() => null);
    throw new Error(detail?.detail || `API error: ${response.status} ${response.statusText}`);
  }

  return response.json();
}

export async function ingestBook(): Promise<{ status: string; task_id: string; collection: string }> {
  return fetchWithAuth('/api/admin/ingest/book', { method: 'POST' });
}

// ── Admin write actions (real backend endpoints) ─────────────────────────────
export async function promoteAdmin(email: string): Promise<{ ok: boolean; message?: string; user_id?: string }> {
  return fetchWithAuth('/api/admin/admins/promote', {
    method: 'POST',
    body: JSON.stringify({ email }),
  });
}

export async function demoteAdmin(userId: string): Promise<{ ok: boolean; message?: string; user_id?: string }> {
  return fetchWithAuth('/api/admin/admins/demote', {
    method: 'POST',
    body: JSON.stringify({ user_id: userId }),
  });
}

export async function upsertAlertRule(rule: Partial<import('@/admin/types').AlertRule> & { id?: string }): Promise<{ ok: boolean; id?: string; message?: string }> {
  return fetchWithAuth('/api/admin/alert-rules', {
    method: 'POST',
    body: JSON.stringify(rule),
  });
}

export async function deleteAlertRule(id: string): Promise<{ ok: boolean; id: string; message?: string }> {
  return fetchWithAuth(`/api/admin/alert-rules/${encodeURIComponent(id)}`, { method: 'DELETE' });
}

export async function activatePromptVersion(id: string): Promise<{ ok: boolean; id: string; message?: string }> {
  return fetchWithAuth(`/api/admin/prompts/${encodeURIComponent(id)}/activate`, { method: 'POST' });
}

export async function upsertGoldenQuestion(q: Partial<import('@/admin/types').GoldenQuestion> & { id?: string }): Promise<{ ok: boolean; id?: string; message?: string }> {
  return fetchWithAuth('/api/admin/golden-questions', {
    method: 'POST',
    body: JSON.stringify(q),
  });
}

export async function deleteGoldenQuestion(id: string): Promise<{ ok: boolean; id: string; message?: string }> {
  return fetchWithAuth(`/api/admin/golden-questions/${encodeURIComponent(id)}`, { method: 'DELETE' });
}

export async function triggerReingest(source: string, mode = 'contextual'): Promise<{ task_id: string; source: string; mode: string; status: string }> {
  return fetchWithAuth('/api/admin/reingest', {
    method: 'POST',
    body: JSON.stringify({ source, mode }),
  });
}

export async function listLogs(filters?: { level?: string; search?: string; from?: Date; to?: Date }): Promise<import('@/admin/types').AppLog[]> {
  const params = new URLSearchParams();
  if (filters?.level) params.set('level', filters.level);
  if (filters?.search) params.set('search', filters.search);
  if (filters?.from) params.set('from_date', filters.from.toISOString());
  if (filters?.to) params.set('to_date', filters.to.toISOString());
  return fetchWithAuth(`/api/admin/logs?${params.toString()}`);
}

// ── Cache Management ──────────────────────────────────────────────────────
export async function getCacheMetrics(): Promise<import('@/admin/types').CacheMetrics> {
  return fetchWithAuth('/api/metrics/cache');
}

export async function clearCache(): Promise<import('@/admin/types').CacheClearResult> {
  return fetchWithAuth('/api/admin/clear-cache', { method: 'POST' });
}

// ── Eval runner (admin only) ────────────────────────────────────────────────
// ADV-04: model-only. The `eval-run` edge function asks a general model, judged by the same
// model. It does not call the Mukthi Guru backend, so it does not test the product.
export async function runEval(name?: string) {
  const { data, error } = await supabase.functions.invoke('eval-run', {
    body: { name },
  });
  if (error) throw new Error(error.message);
  return data;
}

// ── Telemetry Events (admin only) ───────────────────────────────────────────
export async function listTelemetryEvents(
  filters: TelemetryFilters,
): Promise<TelemetryResponse> {
  const {
    user_id,
    session_id,
    metric_type,
    user_message_id,
    from,
    to,
    limit = 100,
    offset = 0,
  } = filters;

  const { data, error } = await supabase.functions.invoke('admin-telemetry', {
    timeout: 15000,
    body: {
      user_id,
      session_id,
      metric_type,
      user_message_id,
      from: from?.toISOString(),
      to: to?.toISOString(),
      limit,
      offset,
    },
  });

  if (error) {
    console.error('listTelemetryEvents failed', error);
    throw new Error(error.message || 'Failed to fetch telemetry events');
  }

  return {
    data: data?.data ?? [],
    count: data?.count ?? 0,
    limit: data?.limit ?? limit,
    offset: data?.offset ?? offset,
  };
}

export async function listQueueJobs(limit = 100): Promise<QueueResponse> {
  return withDevFallback(
    'listQueueJobs',
    () => fetchWithAuth(`/api/admin/queue?limit=${limit}`),
    () => ({ jobs: [], queue_enabled: false, total: 0 }),
  );
}

export interface RagFlowGraphNode {
  id: string;
  label: string;
  avg_latency_ms: number;
  invocation_count: number;
}
export interface RagFlowGraphEdge {
  id: string;
  source: string;
  target: string;
  animated?: boolean;
}
export interface RagFlowGraph {
  strategy: string;
  nodes: RagFlowGraphNode[];
  edges: RagFlowGraphEdge[];
}
export async function getRagFlowGraph(strategy: string): Promise<RagFlowGraph> {
  return withDevFallback(
    'getRagFlowGraph',
    () => fetchWithAuth(`/api/admin/rag-flow-graph?strategy=${strategy}`),
    () => ({
      strategy,
      nodes: [
        { id: 'intent_router', label: 'Intent Router', avg_latency_ms: 250, invocation_count: 10 },
        { id: 'retrieve_documents', label: 'Retrieve Documents', avg_latency_ms: 850, invocation_count: 10 },
        { id: 'generate_answer', label: 'Generate Answer', avg_latency_ms: 1800, invocation_count: 10 },
      ],
      edges: [
        { id: 'e-intent_router-retrieve_documents', source: 'intent_router', target: 'retrieve_documents', animated: true },
        { id: 'e-retrieve_documents-generate_answer', source: 'retrieve_documents', target: 'generate_answer', animated: true },
      ],
    }),
  );
}

/* ── OKF management (Phase 5) ─────────────────────────────────────────────── */
export interface OkfEntry {
  review_id?: string;
  title: string;
  type: string;
  source: string;
  tags: string[];
  body_preview: string;
  verified?: { by: string; at: string };
  lifecycle_state?: string;
}

export async function listOkfEntries(
  typeFilter?: string,
  lifecycleState?: string,
): Promise<{ entries: OkfEntry[]; total: number }> {
  const params = new URLSearchParams();
  if (typeFilter) params.set('type_filter', typeFilter);
  if (lifecycleState) params.set('lifecycle_state', lifecycleState);
  const qs = params.toString();
  return fetchWithAuth(`/api/admin/okf${qs ? `?${qs}` : ''}`);
}

export async function compileOkfIndex(
  sync = false,
): Promise<{ ok?: boolean; status: string; path?: string; task_id?: string | null; mode?: string }> {
  const qs = sync ? '?sync=true' : '';
  return fetchWithAuth(`/api/admin/okf/compile${qs}`, { method: 'POST' });
}

export async function extractOkfEntries(payload: {
  topic?: string;
  video_id?: string;
  limit?: number;
  mode?: 'direct' | 'celery';
} = {}): Promise<{ status: string; task_id?: string; entries_written?: number; paths?: string[]; mode: string }> {
  return fetchWithAuth('/api/admin/okf/extract', {
    method: 'POST',
    body: JSON.stringify({ limit: 20, mode: 'direct', ...payload }),
  });
}

export interface OkfTriageItem {
  path: string;
  title: string;
  description?: string;
  source?: string;
  teacher?: string;
  score: number;
}

export interface OkfTriageResult {
  entries: {
    high?: OkfTriageItem[];
    medium?: OkfTriageItem[];
    low?: OkfTriageItem[];
  };
  counts: { high: number; medium: number; low: number };
  total: number;
}

export async function triageOkfStaging(): Promise<OkfTriageResult> {
  return fetchWithAuth('/api/admin/okf/triage-staging', { method: 'POST' });
}

/* ── Governed OKF Reviews & Outbox ────────────────────────────────────────── */
export interface GovernedOkfReviewsResponse {
  reviews: GovernedOkfReview[];
  outbox: CorpusSyncOutboxRow[];
  summary: { total_reviews: number; projected: number; pending_outbox: number };
}

export async function listGovernedOkfReviews(): Promise<GovernedOkfReviewsResponse> {
  return fetchWithAuth('/api/admin/okf/governed-reviews');
}

export async function upsertGovernedOkfReview(payload: {
  review_id?: string;
  evidence_id: string;
  tenant_id?: string;
  title: string;
  body: string;
  concepts?: string[];
  review_ref: string;
  review_status?: 'approved' | 'rejected';
}): Promise<{ ok: boolean; review: GovernedOkfReview }> {
  return fetchWithAuth('/api/admin/okf/governed-reviews', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function decideGovernedOkfReview(
  reviewId: string,
  decision: 'approved' | 'rejected',
  reviewRef?: string,
): Promise<{ ok: boolean; review: GovernedOkfReview }> {
  return fetchWithAuth(`/api/admin/okf/governed-reviews/${encodeURIComponent(reviewId)}/decision`, {
    method: 'POST',
    body: JSON.stringify({ decision, ...(reviewRef ? { review_ref: reviewRef } : {}) }),
  });
}

export async function drainOkfOutbox(sync = true): Promise<{
  ok: boolean;
  status: string;
  mode?: string;
  delivered?: number;
  task_id?: string;
  counts?: Record<string, number>;
}> {
  return fetchWithAuth(`/api/admin/okf/outbox/drain?sync=${sync ? 'true' : 'false'}`, {
    method: 'POST',
  });
}

/* ── OKF Review Queue ──────────────────────────────────────────────────────── */
export interface OkfReviewItem {
  id: string;
  entry_json: Record<string, unknown>;
  source_video_id?: string;
  source_video_title?: string;
  guru_slug?: string;
  status: string;
  lifecycle_state?: string;
  created_at: string;
  reviewer_notes?: string;
}

export async function listOkfReviewQueue(status = 'pending'): Promise<OkfReviewItem[]> {
  return fetchWithAuth(`/api/admin/okf/review?status=${encodeURIComponent(status)}`);
}

export async function approveOkfReview(reviewId: string): Promise<{ status: string; lifecycle_state?: string; file: string }> {
  return fetchWithAuth(`/api/admin/okf/review/${encodeURIComponent(reviewId)}/approve`, { method: 'POST' });
}

export async function rejectOkfReview(reviewId: string, notes?: string): Promise<{ status: string; lifecycle_state?: string }> {
  return fetchWithAuth(`/api/admin/okf/review/${encodeURIComponent(reviewId)}/reject`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reviewer_notes: notes }),
  });
}

export async function revokeOkfReview(
  reviewId: string,
  reviewerNotes?: string,
): Promise<{
  status: string;
  lifecycle_state?: string;
  review_id?: string;
  quarantined_path?: string;
  compiled_path?: string;
}> {
  return fetchWithAuth(`/api/admin/okf/review/${encodeURIComponent(reviewId)}/revoke`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reviewer_notes: reviewerNotes ?? null }),
  });
}

/* ── Global Settings management ─────────────────────────────────────────────── */
export interface GlobalSettings {
  web_search_allowed_domains: string[];
  telemetry_retention_days?: number;
  redact_pii?: boolean;
}

export async function getGlobalSettings(): Promise<GlobalSettings> {
  return fetchWithAuth('/api/admin/settings');
}

export async function updateGlobalSettings(settings: Partial<GlobalSettings>): Promise<{
  status: string;
  web_search_allowed_domains: string[];
  telemetry_retention_days?: number;
  redact_pii?: boolean;
}> {
  return fetchWithAuth('/api/admin/settings', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(settings),
  });
}

// ── Staging queue (iceberg-style quality review) ────────────────────
export interface StagingQueueItem {
  id: string;
  created_at: string;
  source_url: string;
  quality_score: number;
  fail_reasons?: string[];
  content_preview?: string;
}
export async function listStagingQueue(status = 'pending'): Promise<StagingQueueItem[]> {
  const params = new URLSearchParams({ status });
  return fetchWithAuth(`/api/admin/staging?${params.toString()}`);
}

export async function reviewStagingItem(
  id: string,
  action: 'approve' | 'reject',
  notes?: string,
): Promise<{ status: string; message?: string }> {
  return fetchWithAuth(`/api/admin/staging/${id}/review`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, notes }),
  });
}
// ── Observability Summary ─────────────────────────────────────────────────
export async function fetchObservabilitySummary() {
  return fetchWithAuth('/api/admin/observability/summary');
}

export async function fetchCostBreakdown(tenantId?: string): Promise<CostBreakdown> {
  const qs = tenantId ? `?tenant_id=${encodeURIComponent(tenantId)}` : '';
  return fetchWithAuth(`/api/admin/cost-breakdown${qs}`);
}

export async function fetchCostUsage(days = 30) {
  return fetchWithAuth(`/api/admin/cost/usage?days=${days}`);
}

// ── Routing Dashboard ───────────────────────────────────────────────────────
export async function getRoutingDistribution(hours: number) {
  return fetchWithAuth(`/api/admin/routing/distribution?hours=${hours}`);
}

export async function getRoutingTiers(hours: number) {
  return fetchWithAuth(`/api/admin/routing/tiers?hours=${hours}`);
}

export async function getRoutingTimeseries(hours: number, bucketMinutes: number = 60) {
  return fetchWithAuth(`/api/admin/routing/timeseries?hours=${hours}&bucket_minutes=${bucketMinutes}`);
}

export async function getRoutingLayers(hours: number) {
  return fetchWithAuth(`/api/admin/routing/layers?hours=${hours}`);
}

export async function getRoutingConfidence(hours: number) {
  return fetchWithAuth(`/api/admin/routing/confidence?hours=${hours}`);
}

// ── Speaker Attribution & Dialogue ─────────────────────────────────────────
export async function getAttributionQueue(): Promise<AttributionQueueItem[]> {
  return fetchWithAuth('/api/admin/attribution/queue');
}

export async function getAttributionVideoDetail(videoId: string): Promise<AttributionVideoDetail> {
  return fetchWithAuth(`/api/admin/attribution/video/${encodeURIComponent(videoId)}`);
}

export async function triageAttributionSpan(
  spanId: string,
  payload: AttributionTriagePayload,
): Promise<{ ok: boolean; message?: string }> {
  return fetchWithAuth(`/api/admin/attribution/span/${encodeURIComponent(spanId)}/triage`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function batchTriageVideo(
  videoId: string,
  action: string,
  spanIds: string[],
  notes?: string,
): Promise<{ ok: boolean; message?: string }> {
  return fetchWithAuth(`/api/admin/attribution/video/${encodeURIComponent(videoId)}/batch-triage`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ video_id: videoId, action, span_ids: spanIds, notes }),
  });
}

// ── Ingestion job status (drives the DAG's live highlight) ───────────────────
export interface FirstPersonIngestJob {
  job_id: string;
  video_url?: string | null;
  status: string;
  stage?: string | null;
  progress_pct: number;
  clips_indexed: number;
  error_message?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export async function getFirstPersonIngestJob(jobId: string): Promise<FirstPersonIngestJob> {
  return fetchWithAuth(`/api/first-person/ingest/status/${encodeURIComponent(jobId)}`);
}

// ── First-person video approval ────────────────────────────────────────────
// Writes need a short-lived CSRF token (bound to the admin's user id) and surface the
// server's validation message, which fetchWithAuth's generic error text would hide.
const VIDEO_ADMIN = '/api/admin/fp-videos';
let videoCsrf: { token: string; fetchedAt: number } | null = null;
const VIDEO_CSRF_MAX_AGE_MS = 50 * 60 * 1000; // server TTL is 60 min

async function getVideoCsrfToken(force = false): Promise<string> {
  if (!force && videoCsrf && Date.now() - videoCsrf.fetchedAt < VIDEO_CSRF_MAX_AGE_MS) {
    return videoCsrf.token;
  }
  const res = await fetchWithAuth(`${VIDEO_ADMIN}/csrf`);
  videoCsrf = { token: String(res.token), fetchedAt: Date.now() };
  return videoCsrf.token;
}

export async function listVideoReview(filters: VideoReviewFilters = {}): Promise<VideoReviewList> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value === undefined || value === '' || value === null) continue;
    params.set(key, String(value));
  }
  const qs = params.toString();
  return fetchWithAuth(`${VIDEO_ADMIN}${qs ? `?${qs}` : ''}`);
}

export async function getVideoReview(
  videoId: string,
): Promise<{ video: VideoReviewRow; audit: VideoAuditEntry[] }> {
  return fetchWithAuth(`${VIDEO_ADMIN}/${encodeURIComponent(videoId)}`);
}

export async function saveVideoDecision(
  videoId: string,
  payload: VideoDecisionPayload,
): Promise<{ ok: boolean; decision: VideoHumanDecision | null; blocks_serving: boolean }> {
  const { data: { session } } = await supabase.auth.getSession();
  const send = async (token: string) =>
    fetch(`${BACKEND_URL}${VIDEO_ADMIN}/${encodeURIComponent(videoId)}`, {
      method: 'PUT',
      signal: AbortSignal.timeout(10000),
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': token,
        ...(session?.access_token ? { Authorization: `Bearer ${session.access_token}` } : {}),
      },
      body: JSON.stringify(payload),
    });
  let response = await send(await getVideoCsrfToken());
  if (response.status === 403) {
    // The token may simply have expired; fetch a fresh one once before giving up.
    response = await send(await getVideoCsrfToken(true));
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (typeof body?.detail === 'string') detail = body.detail;
      else if (Array.isArray(body?.detail)) detail = body.detail.map((d: { msg?: string }) => d.msg).join('; ');
    } catch {
      /* keep the status text */
    }
    throw new Error(response.status === 403 ? 'Admin access denied. Verify your role and MFA.' : detail);
  }
  return response.json();
}

// ── Corpus Point Provenance ──────────────────────────────────────────────────
export async function getCorpusProvenance(pointId: string): Promise<CorpusProvenance> {
  return withDevFallback(
    'getCorpusProvenance',
    async () => fetchWithAuth(`/api/admin/corpus/provenance/${encodeURIComponent(pointId)}`),
    () => ({
      point_id: pointId,
      source_url: 'https://www.youtube.com/watch?v=sample_teaching',
      source_release_version: 2,
      content_checksum: 'sha256:7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1fa3d677284addd200126d9069',
      embedding_model: 'text-embedding-3-large',
      embedding_dimension: 1024,
      chunker_version: 'boundary_v1:512:64',
      gate_verdict: 'pass',
      gate_reason: 'clean_verbatim_transcript',
      asr_method: 'whisper_timestamped_v3',
      align_method: 'gentle_forced_aligner',
      rights_status: 'licensed',
      parent_id: 'parent_unit_42',
      parent_id_scheme: 'hierarchical_v2',
      created_at: new Date().toISOString(),
      ingested_at: new Date().toISOString(),
      audio_start_ms: 32400,
      audio_end_ms: 68100,
    }),
  );
}

// ── Qdrant Vector Health & Optimization ──────────────────────────────────────
export async function getQdrantHealth(): Promise<QdrantIndexHealth> {
  return withDevFallback(
    'getQdrantHealth',
    async () => fetchWithAuth('/api/admin/qdrant/health'),
    () => ({
      status: 'green',
      collection: 'spiritual_wisdom_contextual',
      points_count: 4197,
      segments_count: 3,
      fragmentation_pct: 0,
      optimizer_status: 'ok',
      dimension: 1024,
    }),
  );
}

export async function optimizeQdrant(): Promise<QdrantOptimizeResult> {
  return fetchWithAuth('/api/admin/qdrant/optimize', {
    method: 'POST',
  });
}
