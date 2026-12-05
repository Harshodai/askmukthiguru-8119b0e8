import { z } from 'zod';
import { BACKEND_URL } from './backendUrl';
import { getAccessToken } from './chat/auth';

/**
 * Typed client for POST /api/first-person/query (backend/app/api/first_person.py).
 * Mirrors FirstPersonQueryResponse / FirstPersonPipelineResult.to_dict() —
 * see backend/services/first_person_pipeline.py's `_build_citation`.
 */
export const firstPersonCitationSchema = z.object({
  video_id: z.string(),
  point_id: z.string().nullable().optional(),
  parent_unit_id: z.string().nullable().optional(),
  source_span_id: z.string().nullable().optional(),
  source_span_index: z.number().int().min(0).nullable().optional(),
  guru_id: z.string().nullable().optional(),
  speaker_id: z.string().nullable().optional(),
  title: z.string().nullable().optional(),
  url: z.string().nullable().optional(),
  start_ms: z.number(),
  end_ms: z.number(),
  timestamp_seconds: z.number(),
  // The real speaker as returned by the backend — never hardcode this.
  speaker: z.string(),
  teacher_id: z.string().nullable().optional(),
  // Voiceprint check from _build_citation; only a subset of clips carry it,
  // so falsy here must render as unverified, never as a bare teacher name.
  speaker_verified: z.boolean().nullable().optional(),
  rights_cleared: z.boolean().nullable().optional(),
  transcript_hash: z.string().optional(),
  span_text_sha256: z.string().optional(),
  video_transcript_sha256: z.string().optional(),
  verbatim_text: z.string(),
  /** Optional BCP-47 language of the quote; absent until the backend sends it (D-PA11Y4). */
  quote_language: z.string().nullable().optional(),
  text_snippet: z.string(),
  source_url: z.string(),
  video_url: z.string(),
  playback_start_seconds: z.number().optional(),
  playback_end_seconds: z.number().optional(),
  playback_url: z.string().optional(),
  confidence: z.number(),
  is_verbatim: z.boolean(),
  provenance_kind: z.string(),
  caption_status: z.string(),
});

export const firstPersonStatusSchema = z.enum([
  'success',
  'weak_match',
  'abstained',
  'crisis_redirect',
  'error',
]);

export const editorialSetSchema = z.object({
  status: z.enum(['supported', 'partial', 'conflicted', 'insufficient']),
  primary_intent: z.string().optional(),
  candidate_facets: z.array(z.string()).max(14).optional(),
  teacher_scope: z.string().nullable().optional(),
  facet_coverage: z.record(z.string(), z.enum(['direct', 'indirect', 'absent'])).optional(),
  candidate_contexts: z.number().int().min(0).max(8).optional(),
  selected_contexts: z.number().int().min(0).max(5).optional(),
  planner_version: z.string().optional(),
  selector_version: z.string().optional(),
});

export const firstPersonResponseSchema = z.object({
  answer_text: z.string(),
  citations: z.array(firstPersonCitationSchema),
  status: firstPersonStatusSchema,
  is_direct_answer: z.boolean(),
  latency_ms: z.number(),
  cached: z.boolean().default(false),
  error: z.string().nullable().optional(),
  /** "Related, not a direct answer" pointer for a weak match. The backend keeps
   *  this out of `answer_text` so the served body stays verbatim evidence. */
  related_clips_heading: z.string().nullable().optional(),
  /** Contemplative inquiry shown beside (never inside) the verbatim quote. */
  atma_vichara_inquiry: z.string().nullable().optional(),
  editorial_set: editorialSetSchema.nullable().optional(),
});

export type FirstPersonCitation = z.infer<typeof firstPersonCitationSchema>;
export type FirstPersonStatus = z.infer<typeof firstPersonStatusSchema>;
export type FirstPersonResponse = z.infer<typeof firstPersonResponseSchema>;

export const teachingsLibraryItemSchema = z.object({
  evidence_id: z.string(),
  source_id: z.string(),
  source_url: z.string(),
  title: z.string(),
  teacher: z.string(),
  speaker_verified: z.boolean(),
  start_ms: z.number().nullable().optional(),
  end_ms: z.number().nullable().optional(),
  duration_ms: z.number().nullable().optional(),
  excerpt: z.string(),
  pedagogical_role: z.string(),
  concepts: z.array(z.string()).default([]),
  rights_status: z.string(),
});

export const teachingsLibraryResponseSchema = z.object({
  items: z.array(teachingsLibraryItemSchema),
  total: z.number().int().min(0),
  available: z.boolean(),
  degraded_reason: z.string().nullable().optional(),
  available_teachers: z.array(z.object({ id: z.string(), label: z.string() })).optional(),
});

export type TeachingsLibraryItem = z.infer<typeof teachingsLibraryItemSchema>;
export type TeachingsLibraryResponse = z.infer<typeof teachingsLibraryResponseSchema>;

export type FirstPersonErrorCode =
  | 'disabled'      // 404 — FIRST_PERSON_ROUTE_ENABLED / FIRST_PERSON_MODE is off
  | 'rate_limited'  // 429
  | 'unavailable'   // 503, or any other non-OK status
  | 'invalid_response'
  | 'network';

export class FirstPersonError extends Error {
  code: FirstPersonErrorCode;
  status?: number;
  retryAfterSeconds?: number;

  constructor(code: FirstPersonErrorCode, message: string, status?: number, retryAfterSeconds?: number) {
    super(message);
    this.name = 'FirstPersonError';
    this.code = code;
    this.status = status;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export interface QueryFirstPersonOptions {
  teacherId?: 'preethaji' | 'krishnaji' | 'both';
  maxClips?: number;
  signal?: AbortSignal;
}

export interface FetchTeachingsLibraryOptions {
  q?: string;
  topic?: string;
  teacher?: string;
  pedagogicalRole?: string;
  limit?: number;
  signal?: AbortSignal;
}

async function fetchValidatedFirstPerson<T>(
  endpoint: string,
  init: RequestInit,
  schema: { safeParse: (data: unknown) => { success: true; data: T } | { success: false } },
  messages: { disabled: string; unavailable: string },
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(endpoint, init);
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') throw err;
    throw new FirstPersonError('network', 'Could not reach the backend. Check your connection and try again.');
  }

  if (response.status === 404) {
    throw new FirstPersonError('disabled', messages.disabled, 404);
  }
  if (response.status === 429) {
    const retryAfter = Number(response.headers.get('Retry-After'));
    throw new FirstPersonError(
      'rate_limited',
      'Too many requests — please wait a moment and try again.',
      429,
      Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : undefined,
    );
  }
  if (response.status === 503) {
    throw new FirstPersonError('unavailable', messages.unavailable, 503);
  }
  if (!response.ok) {
    throw new FirstPersonError('unavailable', `Unexpected error (${response.status}).`, response.status);
  }

  let data: unknown;
  try {
    data = await response.json();
  } catch {
    throw new FirstPersonError('invalid_response', 'The server returned an unparseable response.');
  }

  const parsed = schema.safeParse(data);
  if (!parsed.success) {
    throw new FirstPersonError('invalid_response', 'The server returned an unexpected response shape.');
  }
  return parsed.data;
}

export async function queryFirstPerson(
  query: string,
  options?: QueryFirstPersonOptions,
): Promise<FirstPersonResponse> {
  const endpoint = `${BACKEND_URL}/api/first-person/query`;
  const token = await getAccessToken();

  return fetchValidatedFirstPerson(
    endpoint,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({
        query,
        teacher_id: options?.teacherId ?? 'both',
        max_clips: options?.maxClips ?? 3,
      }),
      signal: options?.signal,
    },
    firstPersonResponseSchema,
    {
      disabled: 'First-person verbatim mode is currently disabled.',
      unavailable: 'First-person retrieval is temporarily unavailable.',
    },
  );
}

export async function fetchTeachingsLibrary(
  options?: FetchTeachingsLibraryOptions,
): Promise<TeachingsLibraryResponse> {
  const params = new URLSearchParams();
  const q = options?.q?.trim();
  const topic = options?.topic?.trim();
  const teacher = options?.teacher?.trim();
  const role = options?.pedagogicalRole?.trim();

  if (q) params.set('q', q);
  if (topic) params.set('topic', topic);
  if (teacher && teacher.toLowerCase() !== 'all') params.set('teacher', teacher);
  if (role && role.toLowerCase() !== 'all') params.set('pedagogical_role', role);
  if (typeof options?.limit === 'number' && Number.isFinite(options.limit)) {
    params.set('limit', String(options.limit));
  }

  const qs = params.toString();
  const endpoint = `${BACKEND_URL}/api/teachings/library${qs ? `?${qs}` : ''}`;
  const token = await getAccessToken();

  return fetchValidatedFirstPerson(
    endpoint,
    {
      method: 'GET',
      headers: {
        Accept: 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      signal: options?.signal,
    },
    teachingsLibraryResponseSchema,
    {
      disabled: 'Teaching clip library is not enabled on this deployment.',
      unavailable: 'Teaching clip library is temporarily unavailable.',
    },
  );
}
