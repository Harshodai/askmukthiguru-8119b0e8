import { supabase } from '@/integrations/supabase/client';
import { loadProfile } from '@/lib/profileStorage';
import { getCurrentConfig } from './config';
import { getAccessToken, refreshAccessToken } from './auth';
import { assertCurrentChatHistoryScope, scopedChatAccessToken, type ChatHistoryScope } from '../chatHistoryScope';
import { getAnonSessionToken, refreshAnonSessionToken } from './anonSession';
import { isAnonTokenRejected } from './anonRejected';
import { buildAssistantContext } from './assistant';
import { httpStatusToErrorCode } from './errors';
import { fetchWithRetry, BACKPRESSURE_ONLY_STATUSES, SERVER_BUSY_HELPLINE_MESSAGE } from './fetchWithRetry';
import { recordMetric } from './telemetry';
import { publishQuota } from './quotaEvents';
import { placeholderReply } from './placeholder';
import { checkBackendHealth, getHealthStatus } from './health';
import type { AIErrorCode, AIResponse, MessagePayload, ResponsePreferences } from './types';
import { normalizeCitations, normalizeRelatedClips } from './types';
import type { PersonalizeTeachingRef } from './personalize';

// ponytail: word-list heuristic, not an LLM call — cheap enough to run on every send.
const REFERENTIAL_WORDS = ['earlier', 'before', 'previously', 'you said', 'you mentioned',
  'that practice', 'what about', 'the one', 'first', 'second', 'third'];

const buildRequestBody = (
  _systemPrompt: string | undefined,
  messages: MessagePayload[],
  userMessage: string,
  meditationStep: number,
  sessionId: string | undefined,
  summary: string | undefined,
  lastSereneMindAt: number | null | undefined,
  seekerContext: string | undefined,
  incognito: boolean,
  responsePreferences?: ResponsePreferences,
  attachmentContext?: string,
  languageOverride?: string,
  personalizeTeaching?: PersonalizeTeachingRef,
) => {
  return JSON.stringify({
    // No client system prompt: the backend drops role=system by design (a client
    // must not steer generation), which logged a WARNING on every chat (2026-11-19).
    messages: messages.slice(-(REFERENTIAL_WORDS.some((w) => userMessage.toLowerCase().includes(w)) ? 40 : 20)),
    user_message: userMessage,
    ...(summary && !incognito ? { conversation_summary: summary.slice(0, 4000) } : {}),
    meditation_step: meditationStep,
    session_id: sessionId,
    language: languageOverride ?? getCurrentConfig().language ?? 'en',
    incognito,
    // Profile voice preference; backend applies it as a generation-time persona hint.
    ...(!incognito ? { guru_tone: loadProfile().guruTone } : {}),
    // Keep a temporary request self-contained: no durable-profile or prior
    // session context is sent alongside its current message.
    ...(!incognito && responsePreferences ? { response_preferences: { mode: responsePreferences.mode, include_practice: responsePreferences.includePractice, include_reflection: responsePreferences.includeReflection, action_depth: responsePreferences.actionDepth } } : {}),
    ...(!incognito && lastSereneMindAt != null
      ? { last_serene_mind_at: lastSereneMindAt / 1000 }
      : {}),
    ...(!incognito && seekerContext ? { seeker_context: seekerContext } : {}),
    ...(!incognito && attachmentContext ? { attachment_context: attachmentContext.slice(0, 8000) } : {}),
    ...(!incognito && personalizeTeaching ? { personalize_teaching: personalizeTeaching } : {}),
    ...buildAssistantContext(),
  });
};

export interface ChatUploadResult {
  attachment_context: string;
  attachments: Array<{
    name: string;
    mime_type: string;
    size_bytes: number;
    sha256: string;
    status: string;
    context: string;
  }>;
  ephemeral: boolean;
  retention_seconds: number;
}

export const uploadChatAttachment = async (
  file: File,
  language?: string,
  historyScope?: ChatHistoryScope,
): Promise<ChatUploadResult> => {
  const { endpoint } = getCurrentConfig();
  if (!endpoint) throw new Error('Chat upload is not configured');
  const uploadEndpoint = endpoint.replace(/\/api\/chat\/?$/, '/api/chat/upload');
  const token = historyScope ? scopedChatAccessToken(historyScope) : await getAccessToken();
  const anonSessionToken = token ? null : await getAnonSessionToken();
  const form = new FormData();
  form.append('files', file, file.name);
  if (language) form.append('language_code', language);
  if (anonSessionToken) form.append('session_id', anonSessionToken);
  assertCurrentChatHistoryScope(historyScope);
  const response = await fetch(uploadEndpoint, {
    method: 'POST',
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: form,
    ...(historyScope ? { signal: historyScope.signal } : {}),
  });
  if (!response.ok) {
    let detail = `Upload failed: ${response.status}`;
    try {
      const body = await response.json();
      if (typeof body?.detail === 'string') detail = body.detail;
    } catch {
      // Keep status-based error when server response is not JSON.
    }
    throw new Error(detail);
  }
  return response.json() as Promise<ChatUploadResult>;
};

export const sendMessage = async (
  messages: MessagePayload[],
  userMessage: string,
  meditationStep: number = 0,
  summary?: string,
  sessionId?: string,
  /** Unix ms of last completed Serene Mind session (from localStorage) */
  lastSereneMindAt?: number | null,
  seekerContext?: string,
  incognito: boolean = false,
  userMessageId?: string,
  lastMessageId?: string,
  responsePreferences?: ResponsePreferences,
  attachmentContext?: string,
  languageOverride?: string,
  personalizeTeaching?: PersonalizeTeachingRef,
  historyScope?: ChatHistoryScope,
): Promise<AIResponse> => {
  const { provider, endpoint, systemPrompt } = getCurrentConfig();

  if (provider === 'placeholder') {
    return placeholderReply();
  }

  if (provider === 'custom' && endpoint) {
    let token = historyScope ? scopedChatAccessToken(historyScope) : await getAccessToken();
    // M5: anonymous users must echo a server-signed token, not a
    // client-asserted conversation id (backend rejects unsigned ids).
    let effectiveSessionId = ((!historyScope || !token) && await getAnonSessionToken()) || sessionId;

    const buildBody = () => buildRequestBody(
      systemPrompt,
      messages,
      userMessage,
      meditationStep,
      effectiveSessionId,
      summary,
      lastSereneMindAt,
      seekerContext,
      incognito,
      responsePreferences,
      attachmentContext,
      languageOverride,
      personalizeTeaching,
    );

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 120_000);
    const abortForSessionChange = () => controller.abort();
    if (historyScope?.signal.aborted) abortForSessionChange();
    historyScope?.signal.addEventListener('abort', abortForSessionChange, { once: true });

    // fetchWithRetry, not bare fetch: this is the fallback the UI drops to when
    // streaming fails, and the admission semaphore (max_concurrent_chat) sheds
    // load with 503 + Retry-After. The streaming path already retried those;
    // a bare fetch here turned a survivable shed into a visible error for the
    // seeker. Retries only 429/502/503/504 — a 401 still falls through to the
    // token-refresh branch below.
    const doFetch = (signal?: AbortSignal) => {
      assertCurrentChatHistoryScope(historyScope);
      return fetchWithRetry(
        endpoint,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          },
          body: buildBody(),
        },
        3,
        signal || controller.signal,
        BACKPRESSURE_ONLY_STATUSES,
      );
    };

    const startMs = Date.now();
    try {
      let response = await doFetch();

      // A cached anonymous token can expire between reloads. Refresh it once
      // before surfacing an authentication error; authenticated users retain
      // the existing access-token refresh path below.
      if (!token && (response.status === 401 || (await isAnonTokenRejected(response)))) {
        const refreshedAnon = await refreshAnonSessionToken();
        if (refreshedAnon) {
          effectiveSessionId = refreshedAnon;
          response = await doFetch();
        }
      }

      // Authenticated 401: refresh once and retry BEFORE the 202 check so a
      // queued-job response from the retry is polled like the first attempt.
      if (response.status === 401 && token) {
        const newToken = await refreshAccessToken();
        if (newToken && (!historyScope || newToken === scopedChatAccessToken(historyScope))) {
          token = newToken;
          response = await fetch(endpoint, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              Authorization: `Bearer ${newToken}`,
            },
            body: buildBody(),
            ...(historyScope ? { signal: controller.signal } : {}),
          });
        }
      }

      // Queue integration: 202 Accepted → poll job endpoint until completed/failed
      if (response.status === 202) {
        const jobData = await response.json();
        assertCurrentChatHistoryScope(historyScope);
        publishQuota(jobData.quota);
        const jobId = jobData.job_id;
        if (!jobId) {
          return { content: '', error: 'Queue returned 202 but no job_id', errorCode: 'unknown' };
        }
        // poll_url from the backend is host-relative — resolve it against baseUrl
        // (see streaming.ts) so cross-origin deploys (Lovable + Railway) don't
        // fetch it against the frontend's own origin.
        const baseUrl = endpoint.replace(/\/api\/chat\/?$/, '');
        const rawPollUrl = jobData.poll_url || `/api/jobs/${jobId}`;
        const pollUrl = /^https?:\/\//.test(rawPollUrl) ? rawPollUrl : `${baseUrl}${rawPollUrl}`;
        const pollStart = Date.now();
        let pollDelayMs = 250;
        while (Date.now() - pollStart < 120_000) {
          assertCurrentChatHistoryScope(historyScope);
          try {
            const pollResp = await fetch(pollUrl, {
              ...(historyScope ? { signal: controller.signal } : {}),
              headers: {
                ...(token ? { Authorization: `Bearer ${token}` } : {}),
                ...(effectiveSessionId ? { 'X-Session-Id': effectiveSessionId } : {}),
              },
            });
            if (pollResp.status === 400 || pollResp.status === 401 || pollResp.status === 403 || pollResp.status === 404) {
              // Not transient: the job is gone or we are not allowed to read it.
              return {
                content: '',
                error: `Could not retrieve your answer (${pollResp.status}). Please retry your question.`,
                errorCode: httpStatusToErrorCode(pollResp.status),
                status: pollResp.status,
              };
            }
            if (pollResp.ok) {
              const job = await pollResp.json();
              if (job.status === 'completed') {
                const result = job.result;
                await recordMetric({ type: 'ai_response_time', value: Date.now() - startMs, userMessageId, lastMessageId, sessionId: effectiveSessionId, tags: { provider: 'custom', endpoint: 'non-stream-queue' } });
                return {
                  content: result.response || result.content || '',
                  intent: result.intent,
                  citations: normalizeCitations(result.citations),
                  meditationStep: result.meditation_step || 0,
                  blocked: result.blocked || false,
                  blockReason: result.block_reason,
                  proactiveSereneMind: result.proactive_serene_mind ?? null,
                  recommendedCourse: result.recommended_course ?? null,
                  liveLogisticsEvents: result.live_logistics_events ?? [],
                  guidancePlan: result.guidance_plan ?? null,
                  answerEvidence: result.answer_evidence ?? null,
                  groundingState: result.grounding_state ?? 'abstained',
                  faithfulnessScore: result.faithfulness_score ?? null,
                  relevancyScore: result.relevancy_score ?? null,
                  hallucinationFlag: result.hallucination_flag ?? null,
                  verification: result.verification ?? null,
                  citationsVerified: result.citations_verified ?? null,
                  orphanCitationsStripped: result.orphan_citations_stripped ?? null,
                  releaseManifest: result.release_manifest ?? null,
                  provenanceManifest: result.provenance_manifest ?? null,
                  aiProvenance: result.ai_provenance ?? null,
                  traceId: result.trace_id ?? null,
                  latencyMs: result.latency_ms ?? null,
                  modelUsed: result.model_used ?? null,
                  modelProvider: result.model_provider ?? null,
                  queryTier: result.query_tier ?? null,
                  isFirstPersonAbstain:
                    result.is_first_person_abstain ??
                    result.isFirstPersonAbstain ??
                    (result.route_decision === 'first_person_abstain' || result.routeDecision === 'first_person_abstain') ??
                    false,
                  routeDecision: result.route_decision ?? result.routeDecision ?? null,
                  safetyNotices: Array.isArray(result.safety_notices)
                    ? (result.safety_notices as unknown[]).filter(
                        (n): n is string => typeof n === 'string' && n.trim().length > 0,
                      )
                    : [],
                  relatedClips: normalizeRelatedClips(result.related_clips),
                  epistemicCategory:
                    typeof (result.epistemic_category ?? result.epistemicCategory) === 'string'
                      ? String(result.epistemic_category ?? result.epistemicCategory)
                      : null,
                  comprehensionRecovery:
                    result.comprehension_recovery && typeof result.comprehension_recovery === 'object'
                      ? result.comprehension_recovery
                      : result.comprehensionRecovery && typeof result.comprehensionRecovery === 'object'
                        ? result.comprehensionRecovery
                        : null,
                };
              }
              if (job.status === 'failed') {
                return { content: '', error: job.error || 'Job processing failed', errorCode: 'server_error' };
              }
            }
          } catch {
            // Network hiccup — keep polling
          }
          await new Promise(r => setTimeout(r, pollDelayMs));
          pollDelayMs = Math.min(1000, pollDelayMs + 250);
        }
        return { content: '', error: 'The answer took too long. Please retry your question.', errorCode: 'timeout' };
      }

      if (!response.ok) {
        if (response.status === 504) {
          return {
            content: '',
            error: 'The answer took too long. Please retry your question.',
            errorCode: 'timeout',
          };
        }

        {
          let errorData: Record<string, unknown> | undefined;
          try {
            errorData = await response.clone().json();
          } catch {
            // Ignore JSON parse errors
          }
          const isQuota = errorData?.quota_exceeded === true;
          const errorCode = httpStatusToErrorCode(response.status, isQuota, errorData?.error_code);
          // RP-A2: a final 503 carries helpline text (see streaming.ts) and
          // the status, so the error card renders the busy-times helpline
          // copy instead of the generic failure.
          const friendly = response.status === 503
            ? SERVER_BUSY_HELPLINE_MESSAGE
            : errorCode === 'context_exhausted'
            ? 'This conversation has reached its safe context limit.'
            : isQuota
              ? "You've reached the free-message limit. Sign in to continue."
              : `API error: ${response.status}${errorData?.detail ? ` - ${errorData.detail}` : ''}`;
          return {
            content: '',
            error: friendly,
            errorCode,
            status: response.status,
            retryAfterSeconds: typeof errorData?.retry_after_seconds === 'number'
              ? errorData.retry_after_seconds
              : undefined,
            quotaRemaining: typeof errorData?.remaining === 'number' ? errorData.remaining : undefined,
            quotaTotalLimit: typeof errorData?.total_limit === 'number' ? errorData.total_limit : undefined,
          };
        }
      }

      const data = await response.json();
      await recordMetric({ type: 'ai_response_time', value: Date.now() - startMs, userMessageId, lastMessageId, sessionId: effectiveSessionId, tags: { provider: 'custom', endpoint: 'non-stream' } });
      return {
        content: data.response || data.choices?.[0]?.message?.content || data.content,
        intent: data.intent,
        citations: normalizeCitations(data.citations),
        meditationStep: data.meditation_step || 0,
        blocked: data.blocked || false,
        blockReason: data.block_reason,
        proactiveSereneMind: data.proactive_serene_mind ?? null,
        followUpSuggestions: data.follow_up_suggestions ?? [],
        recommendedCourse: data.recommended_course ?? null,
        liveLogisticsEvents: data.live_logistics_events ?? [],
        guidancePlan: data.guidance_plan ?? null,
        answerEvidence: data.answer_evidence ?? null,
        personalizationProvenance: data.personalization_provenance ?? null,
        groundingState: data.grounding_state ?? 'abstained',
        faithfulnessScore: data.faithfulness_score ?? null,
        relevancyScore: data.relevancy_score ?? null,
        hallucinationFlag: data.hallucination_flag ?? null,
        verification: data.verification ?? null,
        citationsVerified: data.citations_verified ?? null,
        orphanCitationsStripped: data.orphan_citations_stripped ?? null,
        releaseManifest: data.release_manifest ?? null,
        provenanceManifest: data.provenance_manifest ?? null,
        aiProvenance: data.ai_provenance ?? null,
        traceId: data.trace_id ?? null,
        latencyMs: data.latency_ms ?? null,
        modelUsed: data.model_used ?? null,
        modelProvider: data.model_provider ?? null,
        queryTier: data.query_tier ?? null,
        isFirstPersonAbstain:
          data.is_first_person_abstain ??
          data.isFirstPersonAbstain ??
          (data.route_decision === 'first_person_abstain' || data.routeDecision === 'first_person_abstain') ??
          false,
        routeDecision: data.route_decision ?? data.routeDecision ?? null,
        safetyNotices: Array.isArray(data.safety_notices)
          ? (data.safety_notices as unknown[]).filter(
              (n): n is string => typeof n === 'string' && n.trim().length > 0,
            )
          : [],
        relatedClips: normalizeRelatedClips(data.related_clips),
        epistemicCategory:
          typeof (data.epistemic_category ?? data.epistemicCategory) === 'string'
            ? String(data.epistemic_category ?? data.epistemicCategory)
            : null,
        comprehensionRecovery:
          data.comprehension_recovery && typeof data.comprehension_recovery === 'object'
            ? data.comprehension_recovery
            : data.comprehensionRecovery && typeof data.comprehensionRecovery === 'object'
              ? data.comprehensionRecovery
              : null,
      };
    } catch (err: unknown) {
      const error = err as Error;
      let code: AIErrorCode = 'network';
      let message = error?.message || 'Connection failed';
      if (error?.name === 'AbortError') {
        code = 'timeout';
        message = 'The request timed out before an answer arrived.';
      } else if (err instanceof TypeError && /fetch|network/i.test(message)) {
        code = 'network';
        // Fire-and-forget health check to update cached status for next request
        checkBackendHealth(endpoint);
        message = getHealthStatus() === 'down'
          ? 'Cannot reach the AskMukthiGuru service right now. Please try again later.'
          : 'Network or backend is unreachable. Please check your connection.';
      } else if (err instanceof DOMException && err.name === 'NotFoundError') {
        code = 'unknown';
        message = 'Could not resolve the backend server address.';
      }
      return {
        content: '',
        error: message,
        errorCode: code,
      };
    } finally {
      clearTimeout(timeoutId);
      historyScope?.signal.removeEventListener('abort', abortForSessionChange);
    }
  }

  // OpenAI direct client-side calls removed for security.
  // API keys must never be stored or used in the browser.
  // Use a server-side proxy (Edge Function) if OpenAI integration is needed.

  // Final fallback: no provider matched or unreachable code path.
  // Return empty content so ChatInterface renders the error state.
  return { content: '', errorCode: 'unknown' as AIErrorCode };
};

export const generateConversationTitle = async (
  firstUserMessage: string,
  options?: { signal?: AbortSignal; historyScope?: ChatHistoryScope },
): Promise<string> => {
  const { provider, endpoint } = getCurrentConfig();
  const fallback = firstUserMessage.trim().slice(0, 48);
  if (!fallback) return 'New conversation';


  // Custom endpoint (calls synchronous /chat/title)
  if (provider === 'custom' && endpoint) {
    try {
      const token = options?.historyScope ? scopedChatAccessToken(options.historyScope) : await getAccessToken();
      const titleUrl = endpoint.endsWith('/chat')
        ? endpoint + '/title'
        : endpoint.replace(/\/$/, '') + '/chat/title';

      const response = await fetch(titleUrl, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify({
          first_message: firstUserMessage,
        }),
        signal: options?.signal ?? options?.historyScope?.signal,
      });

      if (!response.ok) return fallback;
      const data = await response.json();
      const title = (data.title || fallback)
        .split('\n')[0]
        .replace(/^["'`]+|["'`.]+$/g, '')
        .trim();
      return title.length > 60 ? `${title.slice(0, 57)}...` : title || fallback;
    } catch (err) {
      // Aborts are caller-initiated cancellations — surface them so the
      // caller can react; everything else falls back silently.
      if (err instanceof DOMException && err.name === 'AbortError') throw err;
      return fallback;
    }
  }

  return fallback;
};

/** Feedback the server did not accept. `status` is 0 when the request never completed. */
export class FeedbackSubmitError extends Error {
  constructor(public readonly status: number) {
    super(`Feedback not saved (HTTP ${status})`);
    this.name = 'FeedbackSubmitError';
  }
}

/** Resolves only when the server stored the feedback; throws FeedbackSubmitError otherwise. */
export const submitFeedbackToBackend = async (payload: {
  query: string;
  answer: string;
  rating: number;
  feedback_text?: string;
  metadata_json?: Record<string, unknown>;
}, options?: { signal?: AbortSignal; historyScope?: ChatHistoryScope }) => {
  const { provider, endpoint } = getCurrentConfig();
  if (provider !== 'custom' || !endpoint) return;

  // The router is registered at `/api/feedback/`; without the trailing slash
  // production answers 307 to an http:// URL (mixed content, drops Authorization).
  const feedbackEndpoint = endpoint.replace(/\/chat\/?$/, '/feedback/');
  const token = options?.historyScope ? scopedChatAccessToken(options.historyScope) : await getAccessToken();

  let res: Response;
  try {
    res = await fetch(feedbackEndpoint, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify(payload),
      signal: options?.signal ?? options?.historyScope?.signal,
    });
  } catch (err) {
    // Aborts are caller-initiated cancellations — surface them unchanged.
    if (err instanceof DOMException && err.name === 'AbortError') throw err;
    throw new FeedbackSubmitError(0);
  }
  if (!res.ok) throw new FeedbackSubmitError(res.status);
};

export const translateText = async (
  text: string,
  targetLanguage: string,
  sourceLanguage: string = 'en-IN',
  options?: { signal?: AbortSignal; historyScope?: ChatHistoryScope },
): Promise<string | null> => {
  const { endpoint } = getCurrentConfig();
  if (!endpoint) return null;

  try {
    const token = options?.historyScope ? scopedChatAccessToken(options.historyScope) : await getAccessToken();
    const baseUrl = endpoint.replace(/\/api\/chat\/?$/, '');
    const translateUrl = `${baseUrl}/api/translate`;

    const response = await fetch(translateUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({
        text,
        source_language_code: sourceLanguage,
        target_language_code: targetLanguage,
      }),
      signal: options?.signal ?? options?.historyScope?.signal,
    });

    if (!response.ok) return null;
    const data = await response.json();
    return data.translated_text || null;
  } catch (err) {
    // Aborts are caller-initiated cancellations — surface them so the
    // caller can react; everything else falls back to untranslated text.
    if (err instanceof DOMException && err.name === 'AbortError') throw err;
    return null;
  }
};


const memoryExtractionEnabled = import.meta.env.VITE_MEMORY_EXTRACTION_ENABLED === 'true';
/**
 * Fire-and-forget: insert a memory-extraction job into pending_extractions
 * for the Supabase Edge Function to drain.  Runs silently, never blocks
 * the chat, and swallows all errors.
 */
export const queueMemoryExtraction = async (payload: {
  userMessage: string;
  assistantMessage: string;
  conversationId?: string;
}, historyScope?: ChatHistoryScope): Promise<void> => {
  try {
  if (!memoryExtractionEnabled) return;
    const session = historyScope ? null : (await supabase.auth.getSession()).data.session;
    const token = historyScope ? scopedChatAccessToken(historyScope) : session?.access_token;
    const userId = historyScope?.userId ?? session?.user?.id;
    if (!userId) return;
    const metadataTenant = historyScope?.tenantId ?? session?.user?.app_metadata?.tenant_id;
    const tenantId =
      typeof metadataTenant === 'string' && metadataTenant.trim()
        ? metadataTenant.trim()
        : 'oneness';

    // The extraction worker must be able to prove which consent grant permitted
    // this specific payload. Never queue text when consent is absent, stale, or
    // unreadable, and never let a later re-grant retroactively authorize it.
    const consent = supabase
      .from('memory_consent_receipts')
      .select('id,granted,revoked_at,event_sequence')
      .eq('user_id', userId)
      .eq('tenant_id', tenantId)
      .eq('consent_version', 'memory-v1')
      .order('event_sequence', { ascending: false })
      .limit(1)
      .maybeSingle();
    const { data: receipt, error: consentError } = await (historyScope && token
      ? consent.setHeader('Authorization', `Bearer ${token}`)
      : consent);
    if (
      consentError ||
      !receipt ||
      receipt.granted !== true ||
      receipt.revoked_at !== null ||
      typeof receipt.id !== 'string'
    ) return;

    assertCurrentChatHistoryScope(historyScope);
    const insert = supabase.from('pending_extractions').insert({
      user_id: userId,
      tenant_id: tenantId,
      consent_receipt_id: receipt.id,
      payload: {
        user_message: String(payload.userMessage ?? '').slice(0, 2000),
        assistant_message: String(payload.assistantMessage ?? '').slice(0, 4000),
        conversation_id: payload.conversationId ? String(payload.conversationId).slice(0, 200) : undefined,
      },
      status: 'pending',
      attempts: 0,
    });
    const { error: queueError } = await (historyScope && token
      ? insert.setHeader('Authorization', `Bearer ${token}`)
      : insert);
    if (queueError) {
      // Do not log the payload, provider error body, or personal text.
      console.warn('[memory-extraction] queue insert failed', queueError.code ?? 'db_error');
    }
  } catch {
    // Silent — memory extraction is best-effort
  }
};
