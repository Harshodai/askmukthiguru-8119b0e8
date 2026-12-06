import { getCurrentConfig } from './config';
import { publishQuota } from './quotaEvents';
import { getAccessToken, refreshAccessToken } from './auth';
import { assertCurrentChatHistoryScope, scopedChatAccessToken, type ChatHistoryScope } from '../chatHistoryScope';
import { getAnonSessionToken, refreshAnonSessionToken } from './anonSession';
import { isAnonTokenRejected } from './anonRejected';
import { buildAssistantContext } from './assistant';
import { httpStatusToErrorCode } from './errors';
import { fetchWithRetry, SERVER_BUSY_HELPLINE_MESSAGE } from './fetchWithRetry';
import { recordMetric } from './telemetry';
import { loadProfile } from '@/lib/profileStorage';
import type { MessagePayload, ResponsePreferences, StreamChunk } from './types';
import { normalizeCitations, normalizeRelatedClips } from './types';
import type { PersonalizeTeachingRef } from './personalize';

/** Error augmented with HTTP/transport metadata for caller telemetry. */
type RichError = Error & {
  status?: number;
  errorCode?: string;
  quotaRemaining?: number;
  quotaTotalLimit?: number;
  retryAfterSeconds?: number;
};

/**
 * Split an SSE text buffer into complete lines, handling both LF and CRLF
 * line endings. The final (possibly partial) line is the remainder to carry
 * into the next chunk — it must never be treated as a complete event.
 */
export function splitSseLines(buffer: string): { lines: string[]; remainder: string } {
  const lines = buffer.split(/\r?\n/);
  return { lines: lines.slice(0, -1), remainder: lines[lines.length - 1] ?? '' };
}

export const DEFAULT_STREAM_TIMEOUT_MS = 30_000;

async function readWithTimeout<T>(
  promise: Promise<T>,
  timeoutMs: number,
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const timeoutPromise = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        const error = new Error('Stream timed out waiting for server response.');
        (error as RichError).errorCode = 'timeout';
        reject(error);
      }, timeoutMs);
    });
    return await Promise.race([promise, timeoutPromise]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/**
 * Streaming variant of sendMessage. Yields content chunks as they arrive
 * from an SSE/chunked endpoint. Falls back by throwing if streaming is
 * unavailable (caller should catch and use sendMessage instead).
 */
export async function* sendMessageStreaming(
  messages: MessagePayload[],
  userMessage: string,
  meditationStep: number = 0,
  summary?: string,
  sessionId?: string,
  /** Unix ms of last completed Serene Mind session (from localStorage) */
  lastSereneMindAt?: number | null,
  /** Pre-fetched relevant memories, injected into guru-chat as seeker_context. */
  seekerContext?: string,
  /** Ephemeral privacy mode; disables persistence and shared reuse. */
  incognito: boolean = false,
  /** Optional AbortSignal — when aborted, fetch + reader exit cleanly. */
  signal?: AbortSignal,
  /** Stable id of the user message being sent — required for telemetry. */
  userMessageId?: string,
  /** Stable id of the previous assistant message (if any) — for telemetry context. */
  lastMessageId?: string,
  responsePreferences?: ResponsePreferences,
  attachmentContext?: string,
  languageOverride?: string,
  personalizeTeaching?: PersonalizeTeachingRef,
  streamTimeoutMs: number = DEFAULT_STREAM_TIMEOUT_MS,
  historyScope?: ChatHistoryScope,
): AsyncGenerator<StreamChunk> {
  const { provider, endpoint } = getCurrentConfig();
  signal ??= historyScope?.signal;

  // Streaming only works for the custom backend with SSE support
  if (provider !== 'custom' || !endpoint) {
    const err = new Error('Streaming not available for this provider');
    (err as RichError).errorCode = 'unknown';
    throw err;
  }

  const streamEndpoint = endpoint.replace(/\/?$/, '/stream');
  const trimmedMessages = messages.slice(-20);

  // M5: anonymous users must echo a server-signed token, not a
  // client-asserted conversation id (backend rejects unsigned ids).
  const capturedToken = historyScope ? scopedChatAccessToken(historyScope) : undefined;
  let effectiveSessionId = ((!historyScope || !capturedToken) && await getAnonSessionToken()) || sessionId;

  const buildBody = () => JSON.stringify({
    // The backend owns the system prompt; never send a client-side one.
    messages: trimmedMessages,
    user_message: userMessage,
    meditation_step: meditationStep,
    session_id: effectiveSessionId,
    ...(summary && !incognito ? { conversation_summary: summary.slice(0, 4000) } : {}),
    language: languageOverride ?? getCurrentConfig().language ?? 'en',
    incognito,
    // Profile voice preference; backend applies it as a generation-time persona hint.
    ...(!incognito ? { guru_tone: loadProfile().guruTone } : {}),
    // Temporary chat must not transmit profile-derived or prior-session context.
    // These fields are useful in a durable conversation but contradict the
    // isolation promise even if the backend correctly avoids persisting them.
    ...(!incognito && responsePreferences ? { response_preferences: { mode: responsePreferences.mode, include_practice: responsePreferences.includePractice, include_reflection: responsePreferences.includeReflection, action_depth: responsePreferences.actionDepth } } : {}),
    ...(!incognito && lastSereneMindAt != null
      ? { last_serene_mind_at: lastSereneMindAt / 1000 }
      : {}),
    ...(!incognito && seekerContext ? { seeker_context: seekerContext } : {}),
    ...(!incognito && attachmentContext ? { attachment_context: attachmentContext.slice(0, 8000) } : {}),
    ...(!incognito && personalizeTeaching ? { personalize_teaching: personalizeTeaching } : {}),
    ...buildAssistantContext(),
  });

  const doFetch = (tok: string | undefined) => {
    assertCurrentChatHistoryScope(historyScope);
    return fetchWithRetry(streamEndpoint, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        ...(tok ? { Authorization: `Bearer ${tok}` } : {}),
      },
      body: buildBody(),
    }, 3, signal);
  };

  let token = historyScope ? capturedToken : await getAccessToken();

  const startMs = Date.now();
  let response = await doFetch(token);

  // A cached anonymous token can expire between reloads. Refresh it once
  // before surfacing an authentication error; authenticated users retain
  // the existing access-token refresh path below.
  if (!token && (response.status === 401 || (await isAnonTokenRejected(response)))) {
    const refreshedAnon = await refreshAnonSessionToken();
    if (refreshedAnon) {
      effectiveSessionId = refreshedAnon;
      response = await doFetch(token);
    }
  }

  // Auto-retry on 401 with a refreshed token (mirrors non-stream path)
  if (response.status === 401 && token) {
    const refreshed = await refreshAccessToken();
    if (refreshed && (!historyScope || refreshed === scopedChatAccessToken(historyScope))) {
      token = refreshed;
      response = await doFetch(token);
    }
  }

  // Queue integration: 202 Accepted → connect to job SSE stream
  if (response.status === 202) {
    const jobData = await response.json();
    assertCurrentChatHistoryScope(historyScope);
    const jobId = jobData.job_id;
    if (!jobId) {
      const err = new Error('Queue returned 202 but no job_id');
      (err as RichError).errorCode = 'unknown';
      throw err;
    }
    const pos = jobData.queue_position;
    publishQuota(jobData.quota);
    yield {
      type: 'status' as const,
      text: pos && pos > 1
        ? `Queued at position ${pos}…`
        : 'Request queued…',
      jobId,
    };
    // The backend returns a host-relative stream_url (e.g. `/api/chat/stream/{id}`).
    // On Lovable, the frontend and Railway backend are different origins, so a
    // relative fetch() would resolve against the frontend's own origin instead —
    // always resolve it against baseUrl unless it's already absolute.
    const baseUrl = endpoint.replace(/\/api\/chat\/?$/, '');
    const rawStreamUrl = jobData.stream_url || `/api/chat/stream/${jobId}`;
    const streamUrl = /^https?:\/\//.test(rawStreamUrl) ? rawStreamUrl : `${baseUrl}${rawStreamUrl}`;
    assertCurrentChatHistoryScope(historyScope);
    response = await fetch(streamUrl, {
      method: 'GET',
      headers: {
        Accept: 'text/event-stream',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(effectiveSessionId ? { 'X-Session-Id': effectiveSessionId } : {}),
      },
      signal,
    });
    if (!response.ok || !response.body) {
      let errorData: Record<string, unknown> | undefined;
      try {
        errorData = await response.clone().json();
      } catch {
        // Ignore JSON parse errors
      }
      const isQuota = errorData?.quota_exceeded === true;
      const errorCode = httpStatusToErrorCode(response.status, isQuota, errorData?.error_code);
      const errorDetail = errorCode === 'context_exhausted'
        ? 'This conversation has reached its safe context limit.'
        : isQuota
          ? "You've reached the free-message limit. Sign in to continue."
          : `Job stream failed: ${response.status}${errorData?.detail ? ` - ${errorData.detail}` : ''}`;
      const err = new Error(errorDetail);
      (err as RichError).status = response.status;
      (err as RichError).errorCode = errorCode;
      if (typeof errorData?.remaining === 'number') (err as RichError).quotaRemaining = errorData.remaining;
      if (typeof errorData?.total_limit === 'number') (err as RichError).quotaTotalLimit = errorData.total_limit;
      if (typeof errorData?.retry_after_seconds === 'number') (err as RichError).retryAfterSeconds = errorData.retry_after_seconds;
      throw err;
    }
  }

  if (!response.ok || !response.body) {
    let errorData: Record<string, unknown> | undefined;
    try {
      errorData = await response.clone().json();
    } catch {
      // Ignore JSON parse errors
    }
    const isQuota = errorData?.quota_exceeded === true;
    const errorCode = httpStatusToErrorCode(response.status, isQuota, errorData?.error_code);
    // RP-A2: a final 503 carries helpline text so the error state never
    // renders a generic failure to a seeker who may be in distress.
    const errorDetail = response.status === 503
      ? SERVER_BUSY_HELPLINE_MESSAGE
      : errorCode === 'context_exhausted'
      ? 'This conversation has reached its safe context limit.'
      : isQuota
        ? "You've reached the free-message limit. Sign in to continue."
        : `Streaming failed: ${response.status}${errorData?.detail ? ` - ${errorData.detail}` : ''}`;
    const error = new Error(errorDetail);
    (error as RichError).status = response.status;
    (error as RichError).errorCode = errorCode;
    if (typeof errorData?.remaining === 'number') (error as RichError).quotaRemaining = errorData.remaining;
    if (typeof errorData?.total_limit === 'number') (error as RichError).quotaTotalLimit = errorData.total_limit;
    if (typeof errorData?.retry_after_seconds === 'number') (error as RichError).retryAfterSeconds = errorData.retry_after_seconds;
    throw error;
  }

  // Guard against Vite/SPA HTML fallback (when backend isn't running, the dev
  // server returns index.html for /api/chat/stream, which the SSE parser will
  // happily hang on). Detect it early and surface a clear error.
  const contentType = response.headers?.get?.('content-type') || '';
  if (contentType && !contentType.includes('text/event-stream') && !contentType.includes('application/x-ndjson')) {
    const err = new Error(
      `Backend not reachable at ${streamEndpoint} (got content-type: ${contentType}). ` +
      `Set VITE_BACKEND_URL to your FastAPI URL.`,
    );
    (err as RichError).errorCode = 'network';
    throw err;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let currentEvent = 'message'; // tracks the SSE event type
  let doneSeen = false;

  try {
    while (true) {
      if (signal?.aborted) break;
      const { done, value } = await readWithTimeout(reader.read(), streamTimeoutMs);
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const { lines: sseLines, remainder } = splitSseLines(buffer);
      buffer = remainder;
      for (const line of sseLines) {
        // Parse SSE event type lines
        if (line.startsWith('event: ')) {
          currentEvent = line.slice(7).trim();
          continue;
        }
        if (!line.startsWith('data: ')) continue;
        const payload = line.slice(6);
        if (payload.trim() === '[DONE]') {
          if (!signal?.aborted && !doneSeen) {
            throw new Error('The response stream ended before completion metadata was received.');
          }
          await recordMetric({ type: 'ai_response_time', value: Date.now() - startMs, userMessageId, lastMessageId, sessionId: effectiveSessionId, tags: { provider: 'custom', endpoint: 'stream' } });
          return;
        }

        // Yield status events as pipeline step updates
        if (currentEvent === 'status') {
          yield { type: 'status', text: payload.trim() };
          currentEvent = 'message'; // reset for next event
          continue;
        }

        // Yield stage events for bounded graph node completion
        if (currentEvent === 'stage') {
          currentEvent = 'message';
          try {
            const stageData = JSON.parse(payload);
            if (
              stageData &&
              typeof stageData.node === 'string' &&
              typeof stageData.step === 'number' &&
              typeof stageData.total_steps === 'number'
            ) {
              yield {
                type: 'stage',
                node: stageData.node,
                step: stageData.step,
                total_steps: stageData.total_steps,
                strategy: stageData.strategy,
              };
            }
          } catch {
            // Ignore malformed stage payload
          }
          continue;
        }

        if (currentEvent === 'teaching_preview') {
          currentEvent = 'message';
          try {
            const payloadData = JSON.parse(payload);
            const items = Array.isArray(payloadData?.items)
              ? payloadData.items
                  .filter((item: unknown) => item && typeof item === 'object' && typeof (item as { title?: unknown }).title === 'string')
                  .slice(0, 3)
              : [];
            yield { type: 'teaching_preview', items };
          } catch {
            // Ignore malformed optional evidence previews.
          }
          continue;
        }

        // Handle the authoritative normalized answer emitted after raw tokens.
        if (currentEvent === 'final') {
          currentEvent = 'message';
          try {
            const finalText = JSON.parse(payload);
            if (typeof finalText === 'string') yield { type: 'final', text: finalText };
          } catch {
            // Ignore malformed final payload; the token stream remains available.
          }
          continue;
        }

        // Handle done event with final metadata (intent, citations, meditation_step)
        if (currentEvent === 'done') {
          currentEvent = 'message';
          try {
            const meta = JSON.parse(payload);
            doneSeen = true;
            const isFirstPersonAbstain =
              meta.is_first_person_abstain ??
              meta.isFirstPersonAbstain ??
              (meta.route_decision === 'first_person_abstain' || meta.routeDecision === 'first_person_abstain') ??
              false;
            const routeDecision = meta.route_decision ?? meta.routeDecision ?? null;
            yield {
              type: 'done',
              intent: meta.intent ?? 'CASUAL',
              citations: normalizeCitations(meta.citations),
              meditationStep: meta.meditation_step ?? 0,
              blocked: meta.blocked ?? false,
              blockReason: meta.block_reason ?? null,
              proactiveSereneMind: meta.proactive_serene_mind ?? null,
              followUpSuggestions: meta.follow_up_suggestions ?? [],
              confidenceScore: meta.confidence_score ?? null,
              confidenceReason: meta.confidence_reason ?? null,
              recommendedCourse: meta.recommended_course ?? null,
              liveLogisticsEvents: meta.live_logistics_events ?? [],
              guidancePlan: meta.guidance_plan ?? null,
              answerEvidence: meta.answer_evidence ?? null,
              personalizationProvenance: meta.personalization_provenance ?? null,
              groundingState: meta.grounding_state ?? 'abstained',
              faithfulnessScore: meta.faithfulness_score ?? null,
              relevancyScore: meta.relevancy_score ?? null,
              hallucinationFlag: meta.hallucination_flag ?? null,
              verification: meta.verification ?? null,
              citationsVerified: meta.citations_verified ?? null,
              orphanCitationsStripped: meta.orphan_citations_stripped ?? null,
              releaseManifest: meta.release_manifest ?? null,
              provenanceManifest: meta.provenance_manifest ?? null,
              aiProvenance: meta.ai_provenance ?? null,
              traceId: meta.trace_id ?? null,
              latencyMs: meta.latency_ms ?? null,
              modelUsed: meta.model_used ?? null,
              modelProvider: meta.model_provider ?? null,
              queryTier: meta.query_tier ?? null,
              isFirstPersonAbstain,
              routeDecision,
              safetyNotices: Array.isArray(meta.safety_notices)
                ? (meta.safety_notices as unknown[]).filter((n): n is string => typeof n === 'string' && n.trim().length > 0)
                : [],
              relatedClips: normalizeRelatedClips(meta.related_clips),
              epistemicCategory:
                typeof (meta.epistemic_category ?? meta.epistemicCategory) === 'string'
                  ? String(meta.epistemic_category ?? meta.epistemicCategory)
                  : null,
              comprehensionRecovery:
                meta.comprehension_recovery && typeof meta.comprehension_recovery === 'object'
                  ? meta.comprehension_recovery
                  : meta.comprehensionRecovery && typeof meta.comprehensionRecovery === 'object'
                    ? meta.comprehensionRecovery
                    : null,
            };
          } catch {
            // Ignore malformed done payload
          }
          continue;
        }

        // Handle error events
        if (currentEvent === 'error') {
          currentEvent = 'message';
          try {
            const errorData = JSON.parse(payload) as { detail?: unknown; error_code?: unknown; code?: unknown };
            const code = errorData.error_code ?? errorData.code;
            yield {
              type: 'error',
              text: typeof errorData.detail === 'string' ? errorData.detail : payload.trim(),
              errorCode: httpStatusToErrorCode(409, false, code),
            };
          } catch {
            yield { type: 'error', text: payload.trim() };
          }
          continue;
        }

        // Yield token events as content — unescape \\n back to real newlines
        currentEvent = 'message'; // reset
        try {
          const parsed = JSON.parse(payload);
          const chunk = parsed.choices?.[0]?.delta?.content ?? parsed.token ?? parsed.content ?? '';
          if (chunk) yield { type: 'token', text: chunk.replace(/\\n/g, '\n') };
        } catch {
          // Non-JSON SSE line — yield raw text (unescape newlines)
          if (payload) yield { type: 'token', text: payload.replace(/\\n/g, '\n') };
        }
      }
    }
    if (!signal?.aborted && !doneSeen) {
      const err = new Error('The response stream ended before completion metadata was received.');
      (err as RichError).errorCode = 'stream_interrupted';
      throw err;
    }
    await recordMetric({ type: 'ai_response_time', value: Date.now() - startMs, userMessageId, lastMessageId, sessionId: effectiveSessionId, tags: { provider: 'custom', endpoint: 'stream' } });
  } finally {
    reader.releaseLock();
  }
}
