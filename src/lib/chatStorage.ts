import { z } from 'zod';
import type { AnswerEvidence, BackendMetadata, Citation, GuidancePlan, GroundingState, LiveLogisticsEvent, PersonalizationProvenance, ProactiveSereneMindTrigger, TeachingPreview } from './chat/types';
import type { ComprehensionRecoveryMeta } from './chat/epistemicLabels';
import type { PersonalizeTeachingRef } from './chat/personalize';
import { supabase } from '@/integrations/supabase/client';
import { sha256Hex } from '@/lib/authConstants';
import { Capacitor } from '@capacitor/core';
import { Preferences } from '@capacitor/preferences';
import type { SupportedStorage } from '@supabase/supabase-js';
import {
  captureChatHistoryScope,
  CHAT_HISTORY_PREFIX,
  getCachedChatHistoryScope,
  isCurrentChatHistoryScope,
  scopedChatKey,
  type ChatHistoryScope,
} from './chatHistoryScope';

const isNative = typeof Capacitor !== 'undefined' && Capacitor.isNativePlatform();

const storage: SupportedStorage = isNative
  ? {
      async getItem(key: string) { return (await Preferences.get({ key }))?.value ?? null; },
      async setItem(key: string, value: string) { await Preferences.set({ key, value }); },
      async removeItem(key: string) { await Preferences.remove({ key }); },
    }
  : {
      getItem(key: string) { return Promise.resolve(localStorage.getItem(key)); },
      setItem(key: string, value: string) { localStorage.setItem(key, value); return Promise.resolve(); },
      removeItem(key: string) { localStorage.removeItem(key); return Promise.resolve(); },
    };

const LOCAL_CHAT_KEYS = [
  'askmukthiguru_chat_history',
  'askmukthiguru_conversations',
  'askmukthiguru_current_conversation',
  'askmukthiguru_feedback',
  'askmukthiguru_max_conversations',
  'askmukthiguru_retention_days',
] as const;

const CLOUD_SYNC_TTL_MS = 3_000;
const lastCloudSyncByScope = new Map<string, number>();
const inFlightCloudSyncByScope = new Map<string, Promise<Conversation[]>>();

const scopeSyncKey = (scope: ChatHistoryScope): string => `${scope.generation}:${scope.key}`;

/**
 * Remove locally cached conversation and feedback content on identity changes.
 * This is intentionally storage-adapter based so native Preferences are purged
 * too; callers should await it before presenting the next signed-in session.
 */
export const clearLocalChatData = async ({ includeLegacy = true } = {}): Promise<void> => {
  lastCloudSyncByScope.clear();
  inFlightCloudSyncByScope.clear();
  const nativeKeys = isNative ? (await Preferences.keys()).keys : [];
  const localKeys = Object.keys(localStorage).filter((key) => key.startsWith(CHAT_HISTORY_PREFIX));
  const sessionKeys = Object.keys(sessionStorage).filter((key) => key.startsWith(CHAT_HISTORY_PREFIX));
  // Old entries have no reliable owner metadata. Leave them quarantined on
  // regular auth transitions, and include them in an explicit local erasure.
  const legacy = includeLegacy ? LOCAL_CHAT_KEYS : [];
  for (const key of [...localKeys, ...legacy]) localStorage.removeItem(key);
  for (const key of [...sessionKeys, 'askmukthiguru_stream_checkpoint']) sessionStorage.removeItem(key);
  if (isNative) {
    await Promise.all([...nativeKeys.filter((key) => key.startsWith(CHAT_HISTORY_PREFIX)), ...legacy]
      .map((key) => storage.removeItem(key)));
  }
};

export interface MessageFeedback {
  vote: 'up' | 'down';
  tags: string[];
  comment?: string;
  timestamp: Date;
}

export type MessageErrorKind = 'network' | 'unauthorized' | 'rate_limited' | 'quota_exceeded' | 'context_exhausted' | 'server_error' | 'timeout' | 'connection_refused' | 'dns_failure' | 'backend_down' | 'telemetry_failed' | 'circuit_breaker' | 'unknown';

export interface MessageError {
  kind: MessageErrorKind;
  title: string;
  description: string;
  /** Suggested user action surfaced as a button in the error bubble. */
  actionLabel?: 'retry' | 'sign_in' | 'reload' | 'new_chat';
  /** Whether the error can be retried automatically/by the UI. */
  retryable?: boolean;
  /** Optional technical detail (status code, message) shown in a details disclosure. */
  detail?: string;
}

export interface Message {
  id: string;
  role: 'user' | 'guru';
  content: string;
  timestamp: Date;
  citations?: Citation[];
  /** Small source-backed teaching excerpts surfaced before/during the answer. */
  teachingPreview?: TeachingPreview[];
  confidenceScore?: number;
  /** E3.2 one-line explainable reason for the confidence score (optional, forward-compat). */
  confidenceReason?: string;
  /** Requested language of this message’s rendered content (BCP-47 or base code). */
  language?: string;
  /** T-B14: clip-identifying ref for a personalize turn. Persisted on the user
   *  message so regenerate/edit resends carry the same ref instead of degrading
   *  to a bare personalize prompt with no clip to look up. */
  personalizeTeaching?: PersonalizeTeachingRef;
  feedback?: MessageFeedback;
  /** Memory facts the backend retrieved and used to ground this guru reply. */
  memoriesUsed?: string[];
  /** Non-null when this guru bubble represents a failed response (network/auth/server). */
  error?: MessageError;
  /** Client-authored greeting that opens a conversation. It carries no
   *  backend answer, so it gets no provenance label or answer tools. */
  isWelcome?: boolean;
  /** Follow-up suggestion questions generated by the backend. */
  followUpSuggestions?: string[];
  /** A consent-based Serene Mind offer shown after the teaching response. */
  sereneMindOffer?: ProactiveSereneMindTrigger | null;
  /** Time-bounded event, booking, or schedule information from official sources. */
  liveLogisticsEvents?: LiveLogisticsEvent[];
  /** Structured, optional UI guidance; never derived from answer prose. */
  guidancePlan?: GuidancePlan | null;
  /** Evidence provenance accompanying a guru reply. */
  answerEvidence?: AnswerEvidence | null;
  personalizationProvenance?: PersonalizationProvenance | null;
  groundingState?: GroundingState;
  faithfulnessScore?: number | null;
  relevancyScore?: number | null;
  hallucinationFlag?: boolean | null;
  verification?: BackendMetadata | null;
  citationsVerified?: boolean | null;
  orphanCitationsStripped?: boolean | null;
  releaseManifest?: BackendMetadata | null;
  provenanceManifest?: BackendMetadata | null;
  aiProvenance?: BackendMetadata | null;
  traceId?: string | null;
  latencyMs?: number | null;
  modelUsed?: string | null;
  modelProvider?: string | null;
  queryTier?: string | null;
  isFirstPersonAbstain?: boolean | null;
  routeDecision?: string | null;
  /** Server-side input/output guardrail outcome.  Persist this structured state
   * so a reloaded safety/medical boundary cannot acquire ordinary engagement
   * affordances based on its prose alone. */
  blocked?: boolean;
  blockReason?: string | null;
  /** Platform copy served beside a verbatim clip (compassion framing, safety
   *  boundaries, the support line). Persisted so a reload keeps the notice. */
  safetyNotices?: string[];
  /** Abstain-only related clips (not answers); persisted so a reload keeps them. */
  relatedClips?: Citation[];
  /** First-class epistemic classification of the response. */
  epistemicCategory?: string | null;
  /** Comprehension recovery state when a confusion turn activated strategy selection. */
  comprehensionRecovery?: ComprehensionRecoveryMeta | null;
}

// ── Feedback helpers ──────────────────────────────────────────────
const FEEDBACK_KEY = 'askmukthiguru_feedback';

export const saveFeedback = (messageId: string, feedback: MessageFeedback): void => {
  if (_incognito) return;
  const scope = getCachedChatHistoryScope();
  if (!scope) return;
  try {
    const all = loadAllFeedback();
    all[messageId] = feedback;
    localStorage.setItem(scopedChatKey(scope, FEEDBACK_KEY), JSON.stringify(all));
  } catch (e) {
    console.error('Failed to save feedback:', e);
  }
};

// ── Zod schemas for safe deserialization ─────────────────────────
// Citations used to be stored as bare URL strings; accept both shapes so
// existing local history (pre-title-threading) doesn't fail parsing and get
// wiped by the "corrupted conversations — clearing" fallback below.
const CitationSchema = z.union([
  z.string().transform((url) => ({ url })),
  // .passthrough(): persisted citations keep backend flags (personalized_for,
  // speakerVerified, timestamps) and unknown future fields through a reload
  // instead of being stripped to {url,title} — stripping forced the UI onto
  // the content-sniff fallback after every reload.
  z.object({ url: z.string(), title: z.string().nullable().optional() }).passthrough(),
]);

const MessageSchema = z.object({
  id: z.string(),
  role: z.enum(['user', 'guru']),
  content: z.string(),
  timestamp: z.coerce.date(),
  citations: z.array(CitationSchema).optional(),
  teachingPreview: z.array(z.object({
    title: z.string(),
    teacher: z.string().nullable().optional(),
    url: z.string().url().nullable().optional(),
    excerpt: z.string().nullable().optional(),
  })).max(3).optional(),
  language: z.string().optional(),
  confidenceScore: z.number().optional(),
  confidenceReason: z.string().optional(),
  feedback: z.object({
    vote: z.enum(['up', 'down']),
    tags: z.array(z.string()),
    comment: z.string().optional(),
    timestamp: z.coerce.date(),
  }).optional(),
  memoriesUsed: z.array(z.string()).optional(),
  personalizationProvenance: z.object({
    used: z.boolean(),
    profile_preferences: z.boolean().optional(),
    personal_memory: z.boolean().optional(),
    private_graph_links: z.number().int().nonnegative().optional(),
  }).nullable().optional(),
  liveLogisticsEvents: z.array(z.object({
    event_name: z.string(),
    official_source_url: z.string().url(),
    booking_url: z.string().url().nullable().optional(),
    verified_at: z.string(),
    expires_at: z.string(),
  })).optional(),
  guidancePlan: z.object({
    response_mode: z.string(),
    language: z.string(),
    attribution: z.object({ label: z.string(), source_backed: z.boolean(), teacher_name: z.string().nullable().optional() }),
    action_step: z.object({ title: z.string(), instruction: z.string(), optional: z.boolean(), safety_note: z.string().nullable().optional() }).nullable().optional(),
    reflection_prompt: z.string().nullable().optional(),
  }).nullable().optional(),
  answerEvidence: z.object({
    corpus_id: z.string(),
    release_version: z.number().nullable().optional(),
    model_policy_id: z.string(),
    evidence_support_label: z.string(),
    source_count: z.number(),
    top_source_score: z.number().nullable().optional(),
    citations_verified: z.boolean().nullable().optional(),
  }).nullable().optional(),
  groundingState: z.enum(['grounded', 'abstained', 'safety_redirect', 'system_error']).optional(),
  faithfulnessScore: z.number().nullable().optional(),
  relevancyScore: z.number().nullable().optional(),
  hallucinationFlag: z.boolean().nullable().optional(),
  verification: z.record(z.string(), z.unknown()).nullable().optional(),
  citationsVerified: z.boolean().nullable().optional(),
  orphanCitationsStripped: z.boolean().nullable().optional(),
  releaseManifest: z.record(z.string(), z.unknown()).nullable().optional(),
  provenanceManifest: z.record(z.string(), z.unknown()).nullable().optional(),
  aiProvenance: z.record(z.string(), z.unknown()).nullable().optional(),
  traceId: z.string().nullable().optional(),
  latencyMs: z.number().nullable().optional(),
  modelUsed: z.string().nullable().optional(),
  modelProvider: z.string().nullable().optional(),
  queryTier: z.string().nullable().optional(),
  isFirstPersonAbstain: z.boolean().nullable().optional(),
  routeDecision: z.string().nullable().optional(),
  // Must be declared here or z.object's default strip removes it on reload.
  safetyNotices: z.array(z.string()).optional(),
  relatedClips: z.array(CitationSchema).optional(),
  epistemicCategory: z.string().nullable().optional(),
  comprehensionRecovery: z.object({
    active: z.boolean(),
    strategy_used: z.string().nullable().optional(),
    concept: z.string().nullable().optional(),
    excluded_prior_evidence_ids: z.array(z.string()).optional(),
    feedback_prompt: z.string().nullable().optional(),
  }).nullable().optional(),
  sereneMindOffer: z.object({
    triggered: z.boolean(),
    level: z.string().optional(),
    confidence: z.number().optional(),
    signals: z.array(z.string()).optional(),
    suggested_response: z.string().optional(),
    teachings_prelude: z.string().optional(),
    requires_consent: z.boolean().optional(),
    offer_reason: z.string().optional(),
    duration_seconds: z.number().optional(),
    custom_meditation: z.object({
      source_teaching: z.string().optional(),
      steps: z.array(z.record(z.string(), z.unknown())),
    }).optional(),
  }).nullable().optional(),
  // T-B14: must be declared here or z.object's default strip removes it on
  // every load (loadChatHistory / ConversationSchema.messages parse through
  // this schema) — regenerate/edit would then resubmit the bare personalize
  // prompt with no clip after a reload.
  personalizeTeaching: z.object({
    video_id: z.string(),
    timestamp_seconds: z.number(),
  }).optional(),
});

const ConversationSchema = z.object({
  id: z.string(),
  startedAt: z.coerce.date(),
  updatedAt: z.coerce.date(),
  preview: z.string(),
  messageCount: z.number(),
  messages: z.array(MessageSchema),
  summary: z.string().optional(),
  /**
   * A temporary conversation is an in-memory-only object.  This travels with
   * the conversation rather than relying only on the mutable module-level
   * mode flag: async work (for example title generation) may finish after the
   * user has closed temporary mode.
   */
  isTemporary: z.literal(true).optional(),
});

export const loadAllFeedback = (): Record<string, MessageFeedback> => {
  const scope = getCachedChatHistoryScope();
  if (!scope) return {};
  const key = scopedChatKey(scope, FEEDBACK_KEY);
  try {
    const raw = localStorage.getItem(key);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (typeof parsed !== 'object' || parsed === null) {
        localStorage.removeItem(key);
        return {};
      }
      // Re-hydrate dates
      for (const key of Object.keys(parsed)) {
        if (parsed[key] && typeof parsed[key] === 'object') {
          parsed[key].timestamp = new Date(parsed[key].timestamp);
        }
      }
      return parsed;
    }
  } catch (e) {
    console.error('Failed to load feedback — clearing corrupted data:', e);
    localStorage.removeItem(key);
  }
  return {};
};

export interface Conversation {
  id: string;
  startedAt: Date;
  updatedAt: Date;
  preview: string;
  messageCount: number;
  messages: Message[];
  summary?: string;
  /** Never persist a temporary conversation to local or cloud history. */
  isTemporary?: true;
}

const STORAGE_KEY = 'askmukthiguru_chat_history';
const CONVERSATIONS_KEY = 'askmukthiguru_conversations';
const CURRENT_CONVERSATION_KEY = 'askmukthiguru_current_conversation';
const MAX_CONVERSATIONS_KEY = 'askmukthiguru_max_conversations';
const RETENTION_DAYS_KEY = 'askmukthiguru_retention_days';

let _incognito = false;

export function setIncognitoMode(val: boolean): void {
  _incognito = val;
}

export function isIncognitoMode(): boolean {
  return _incognito;
}

export const getMaxConversations = (): number => {
  try {
    const scope = getCachedChatHistoryScope();
    const raw = scope && localStorage.getItem(scopedChatKey(scope, MAX_CONVERSATIONS_KEY));
    const parsed = raw ? parseInt(raw, 10) : NaN;
    if (!isNaN(parsed) && parsed > 0) return parsed;
  } catch { /* storage is unavailable; use the documented safe default */ }
  return 10;
};

/** Read the user-configured retention window in days (default: 90). */
export const getRetentionDays = (): number => {
  try {
    const scope = getCachedChatHistoryScope();
    const raw = scope && localStorage.getItem(scopedChatKey(scope, RETENTION_DAYS_KEY));
    const parsed = raw ? parseInt(raw, 10) : NaN;
    if (!isNaN(parsed) && parsed > 0) return parsed;
  } catch { /* storage is unavailable; use the documented safe default */ }
  return 90;
};

/** Persist the retention window in days and immediately prune stale conversations. */
export const setRetentionDays = (days: number): void => {
  try {
    const scope = getCachedChatHistoryScope();
    if (!scope) return;
    const clamped = Math.max(1, Math.min(365, days));
    localStorage.setItem(scopedChatKey(scope, RETENTION_DAYS_KEY), clamped.toString());
    void purgeConversationsByAge(clamped, scope);
  } catch { /* storage is unavailable; use the documented safe default */ }
};

export const generateId = (): string => {
  const cryptoObj = typeof window !== 'undefined' ? window.crypto : (typeof crypto !== 'undefined' ? crypto : null);
  if (cryptoObj?.randomUUID) {
    return cryptoObj.randomUUID();
  }
  if (cryptoObj?.getRandomValues) {
    const bytes = new Uint8Array(16);
    cryptoObj.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  return typeof crypto !== 'undefined' && crypto?.randomUUID ? crypto.randomUUID() : '00000000-0000-4000-8000-000000000000';
};

// Legacy functions for backward compatibility
export const saveChatHistory = (messages: Message[]): void => {
  if (_incognito) return;
  const scope = getCachedChatHistoryScope();
  if (!scope) return;
  try {
    localStorage.setItem(scopedChatKey(scope, STORAGE_KEY), JSON.stringify(messages));
  } catch (error) {
    console.error('Failed to save chat history:', error);
  }
};

export const loadChatHistory = (): Message[] => {
  const scope = getCachedChatHistoryScope();
  if (!scope) return [];
  const key = scopedChatKey(scope, STORAGE_KEY);
  try {
    const stored = localStorage.getItem(key);
    if (stored) {
      const parsed = JSON.parse(stored) as StoredConversationRecord[];
      const result = z.array(MessageSchema).safeParse(parsed);
      if (!result.success) {
        console.error('Corrupted chat history — clearing:', result.error.message);
        localStorage.removeItem(key);
        return [];
      }
      return result.data as Message[];
    }
  } catch (error) {
    console.error('Failed to load chat history — clearing corrupted data:', error);
    localStorage.removeItem(key);
  }
  return [];
};

export const clearChatHistory = (): void => {
  try {
    const scope = getCachedChatHistoryScope();
    if (scope) localStorage.removeItem(scopedChatKey(scope, STORAGE_KEY));
  } catch (error) {
    console.error('Failed to clear chat history:', error);
  }
};

/**
 * Rights and speaker flags for a citation-ledger row. Only an explicit `true`
 * from the server counts: an absent flag is recorded as unverified, never as
 * licensed or voice-verified (root CLAUDE.md invariant 23).
 */
export function citationLedgerFlags(c: Pick<Citation, 'rightsCleared' | 'speakerVerified'>): {
  rights_status: 'cleared' | 'unverified';
  speaker_verified: boolean;
} {
  return {
    rights_status: c.rightsCleared === true ? 'cleared' : 'unverified',
    speaker_verified: c.speakerVerified === true,
  };
}

// ── Cloud sync ────────────────────────────────────────────────────
// Mirrors a conversation + its messages into Supabase for authenticated users.
// Fire-and-forget: never blocks the local-first save. Failures are logged only.
async function syncConversationToDb(conversation: Conversation, scope: ChatHistoryScope): Promise<void> {
  // Defense in depth: callers normally reach this only through
  // saveConversation, but cloud sync is itself a persistence boundary.
  if (conversation.isTemporary || !scope.userId || !scope.token || !isCurrentChatHistoryScope(scope)) return;
  const authorization = `Bearer ${scope.token}`;
  try {
    const title = conversation.preview || 'New conversation';
    const { error: conversationError } = await supabase.from('conversations').upsert(
      {
        id: conversation.id,
        user_id: scope.userId,
        title,
        preview: title,
        created_at: conversation.startedAt.toISOString(),
        updated_at: conversation.updatedAt.toISOString(),
        summary: conversation.summary ?? null,
      },
      { onConflict: 'id' },
    ).setHeader('Authorization', authorization);

    if (conversationError || !conversation.messages.length || !isCurrentChatHistoryScope(scope)) return;
    const { data: existing, error: messagesError } = await supabase
      .from('chat_messages')
      .select('id')
      .eq('conversation_id', conversation.id)
      .setHeader('Authorization', authorization);
    if (messagesError || !isCurrentChatHistoryScope(scope)) return;
    const have = new Set((existing ?? []).map((r) => r.id));
    const toInsert = conversation.messages
      .filter((m) => !have.has(m.id))
      .map((m) => ({
        id: m.id,
        conversation_id: conversation.id,
        role: m.role,
        content: m.content,
        // chat_messages.citations is a Postgres text[] column — project down
        // to bare URLs; title is a display-only enrichment kept in local
        // storage, not persisted to this analytics/backup table.
        citations: m.citations?.length ? m.citations.map((c) => c.url) : null,
        confidence_score: m.confidenceScore ?? null,
        created_at: m.timestamp.toISOString(),
      }));
    if (toInsert.length) {
      const { error: insertError } = await supabase.from('chat_messages').insert(toInsert)
        .setHeader('Authorization', authorization);
      if (insertError || !isCurrentChatHistoryScope(scope)) return;

      // PROD-DATA-02: Structured Citation Ledger
      const citationRows: Array<{
        message_id: string;
        span_id: string | null;
        video_id: string;
        guru_id: string;
        start_ms: number;
        end_ms: number;
        verbatim_text: string;
        source_text_hash: string;
        rights_status: string;
        speaker_verified: boolean;
      }> = [];

      for (const m of toInsert) {
        const originalMessage = conversation.messages.find((msg) => msg.id === m.id);
        if (originalMessage?.citations?.length) {
          for (const c of originalMessage.citations) {
            const vid = c.videoId || (c.url ? (c.url.match(/(?:v=|youtu\.be\/|embed\/)([a-zA-Z0-9_-]{11})/)?.[1] ?? '') : '');
            if (vid) {
              const quote = c.quote || c.textSnippet || '';
              // sha256 of the displayed quote, so the ledger hash is comparable
              // with the corpus `source_text_hash`. '' when Web Crypto is absent.
              const hash = quote ? ((await sha256Hex(quote)) ?? '') : '';
              citationRows.push({
                message_id: m.id,
                span_id: c.sourceSpanId || null,
                video_id: vid,
                guru_id: c.teacherId || c.speakerId || (c.speaker ? c.speaker.toLowerCase() : ''),
                start_ms: c.startMs ?? (c.timestampSeconds ? Math.round(c.timestampSeconds * 1000) : 0),
                end_ms: c.endMs ?? 0,
                verbatim_text: quote,
                source_text_hash: hash,
                ...citationLedgerFlags(c),
              });
            }
          }
        }
      }

      if (citationRows.length && isCurrentChatHistoryScope(scope)) {
        // supabase-js resolves with `{ error }` instead of throwing, so a missing
        // table or a denied insert has to be read off the result.
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        const { error: citeErr } = await (supabase as any).from('message_citations').insert(citationRows)
          .setHeader('Authorization', authorization);
        if (citeErr) {
          console.warn('Structured citation persistence skipped:', citeErr.message ?? citeErr);
        }
      }
    }
  } catch (e) {
    console.warn('Conversation cloud-sync skipped:', e);
  }
}

const isUuid = (str: string): boolean => {
  const uuidRegex = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  return uuidRegex.test(str);
};

async function readConversationsRaw(scope: ChatHistoryScope): Promise<string | null> {
  return storage.getItem(scopedChatKey(scope, CONVERSATIONS_KEY));
}

async function writeConversationsRaw(scope: ChatHistoryScope, value: string): Promise<void> {
  if (isCurrentChatHistoryScope(scope)) {
    await storage.setItem(scopedChatKey(scope, CONVERSATIONS_KEY), value);
  }
}

async function removeConversationsRaw(scope: ChatHistoryScope): Promise<void> {
  if (isCurrentChatHistoryScope(scope)) await storage.removeItem(scopedChatKey(scope, CONVERSATIONS_KEY));
}

async function readCurrentIdRaw(scope: ChatHistoryScope): Promise<string | null> {
  return storage.getItem(scopedChatKey(scope, CURRENT_CONVERSATION_KEY));
}

async function writeCurrentIdRaw(scope: ChatHistoryScope, value: string): Promise<void> {
  if (isCurrentChatHistoryScope(scope)) await storage.setItem(scopedChatKey(scope, CURRENT_CONVERSATION_KEY), value);
}

async function removeCurrentIdRaw(scope: ChatHistoryScope): Promise<void> {
  if (isCurrentChatHistoryScope(scope)) await storage.removeItem(scopedChatKey(scope, CURRENT_CONVERSATION_KEY));
}

type StoredMessageRecord = Record<string, unknown> & { id?: string };
type StoredConversationRecord = Record<string, unknown> & { id?: string; messages?: StoredMessageRecord[] };

async function loadLocalConversations(scope: ChatHistoryScope): Promise<Conversation[]> {
  if (!isCurrentChatHistoryScope(scope)) return [];
  let stored: string | null = null;
  let currentId: string | null = null;

  try {
    stored = await readConversationsRaw(scope);
    currentId = await readCurrentIdRaw(scope);
  } catch (storageError) {
    console.error('Storage read error — preserving data and degrading gracefully:', storageError);
    return [];
  }

  if (!isCurrentChatHistoryScope(scope) || !stored) return [];

  let parsed: StoredConversationRecord[];
  try {
    parsed = JSON.parse(stored);
  } catch (parseError) {
    console.error('Failed to parse conversations JSON — clearing corrupted data:', parseError);
    await removeConversationsRaw(scope).catch(() => {});
    return [];
  }

  if (!Array.isArray(parsed)) {
    console.error('Parsed conversations is not an array — clearing corrupted data');
    await removeConversationsRaw(scope).catch(() => {});
    return [];
  }

  // A temporary conversation should never remain in the browser's durable
  // store, even if it was written by an older build before the immutable
  // conversation marker existed. Hiding it from the sidebar alone would
  // leave its title, preview, and messages recoverable from localStorage.
  const temporaryIds = new Set(
    parsed
      .filter((conv) => conv.isTemporary === true && typeof conv.id === 'string')
      .map((conv) => conv.id as string),
  );
  if (temporaryIds.size > 0) {
    parsed = parsed.filter((conv) => conv.isTemporary !== true);
    await writeConversationsRaw(scope, JSON.stringify(parsed));
    if (currentId && temporaryIds.has(currentId)) {
      await removeCurrentIdRaw(scope);
      currentId = null;
    }
  }

  let migrated = false;
  let replacementCurrentId: string | null = null;

  try {
    parsed = parsed.map((conv: StoredConversationRecord) => {
      let convChanged = false;
      let newConvId = conv.id ?? '';

      if (!isUuid(conv.id ?? '')) {
        newConvId = generateId();
        convChanged = true;
        migrated = true;
      }

      if (currentId === (conv.id ?? '') && convChanged) {
        replacementCurrentId = newConvId;
      }

      const messages = (Array.isArray(conv.messages) ? conv.messages : []).map((msg: StoredMessageRecord) => {
        let msgChanged = false;
        let newMsgId = msg.id ?? '';

        if (!isUuid(msg.id ?? '')) {
          newMsgId = generateId();
          msgChanged = true;
          migrated = true;
        }

        if (msgChanged || convChanged) {
          return {
            ...msg,
            id: newMsgId,
          };
        }
        return msg;
      });

      if (convChanged) {
        return {
          ...conv,
          id: newConvId,
          messages,
        };
      } else if (migrated) {
        return {
          ...conv,
          messages,
        };
      }
      return conv;
    });

    if (migrated) {
      await writeConversationsRaw(scope, JSON.stringify(parsed));
    }

    if (replacementCurrentId) {
      await writeCurrentIdRaw(scope, replacementCurrentId);
    }
  } catch (migrationError) {
    console.error('Migration error — preserving data and degrading gracefully:', migrationError);
    return [];
  }

  const result = z.array(ConversationSchema).safeParse(parsed);
  if (!result.success) {
    console.error('Corrupted conversations — clearing:', result.error.message);
    await removeConversationsRaw(scope).catch(() => {});
    return [];
  }
  return isCurrentChatHistoryScope(scope)
    ? (result.data as Conversation[]).filter((c) => !c.isTemporary)
    : [];
}

export const loadConversations = async (expectedScope?: ChatHistoryScope | null): Promise<Conversation[]> => {
  const scope = await captureChatHistoryScope(expectedScope);
  if (!scope || !isCurrentChatHistoryScope(scope)) return [];

  const localConvs = await loadLocalConversations(scope);
  if (!isCurrentChatHistoryScope(scope)) return [];

  if (scope.userId && scope.token) {
    const key = scopeSyncKey(scope);
    const inFlight = inFlightCloudSyncByScope.get(key);
    if (inFlight) {
      return inFlight;
    }
    const lastSyncedAt = lastCloudSyncByScope.get(key) ?? 0;
    const isFresh = lastSyncedAt > 0 && Date.now() - lastSyncedAt < CLOUD_SYNC_TTL_MS;
    if (!isFresh) {
      const synced = await syncConversationsFromCloud(scope);
      return isCurrentChatHistoryScope(scope) ? synced : [];
    }
  }

  return localConvs;
};

/**
 * PROD-MEM-02 / UX-006: Bidirectional cross-device conversation synchronization.
 * Pulls recent conversations from Supabase for authenticated users and merges
 * them with local conversations by ID and latest timestamp.
 */
export async function syncConversationsFromCloud(expectedScope?: ChatHistoryScope | null): Promise<Conversation[]> {
  const scope = await captureChatHistoryScope(expectedScope);
  if (!scope?.userId || !scope.token || !isCurrentChatHistoryScope(scope)) return [];

  const userId = scope.userId;
  const token = scope.token;
  const key = scopeSyncKey(scope);
  const existingInFlight = inFlightCloudSyncByScope.get(key);
  if (existingInFlight) {
    return existingInFlight;
  }

  const runSync = async (): Promise<Conversation[]> => {
    const authorization = `Bearer ${token}`;
    const local = await loadLocalConversations(scope);
    if (!isCurrentChatHistoryScope(scope)) return [];

    try {
      const { data: cloudConvs, error: convError } = await supabase
        .from('conversations')
        .select('id, title, preview, summary, created_at, updated_at')
        .eq('user_id', userId)
        .order('updated_at', { ascending: false })
        .limit(50)
        .setHeader('Authorization', authorization);

      if (convError || !cloudConvs || !isCurrentChatHistoryScope(scope)) {
        return local;
      }

      lastCloudSyncByScope.set(key, Date.now());
      if (cloudConvs.length === 0) {
        return local;
      }

      const localMap = new Map<string, Conversation>(local.filter(c => !c.isTemporary).map(c => [c.id, c]));
      const idsToFetch = cloudConvs
        .filter((cc) => {
          const existing = localMap.get(cc.id);
          if (!existing) return true;
          const cloudUpdatedMs = cc.updated_at ? new Date(cc.updated_at).getTime() : 0;
          const localUpdatedMs = new Date(existing.updatedAt).getTime();
          return cloudUpdatedMs > localUpdatedMs;
        })
        .map((c) => c.id);

      const msgsByConv = new Map<string, Message[]>();
      let msgFetchOk = true;

      if (idsToFetch.length > 0 && isCurrentChatHistoryScope(scope)) {
        const { data: messages, error: msgError } = await supabase
          .from('chat_messages')
          .select('*')
          .in('conversation_id', idsToFetch)
          .order('created_at', { ascending: true })
          .setHeader('Authorization', authorization);

        if (msgError) {
          msgFetchOk = false;
        } else if (messages) {
          for (const m of messages) {
            const cid = m.conversation_id;
            if (!msgsByConv.has(cid)) msgsByConv.set(cid, []);
            const role: 'user' | 'guru' = m.role === 'user' ? 'user' : 'guru';
            msgsByConv.get(cid)!.push({
              id: m.id,
              role,
              content: m.content,
              timestamp: new Date(m.created_at || Date.now()),
            });
          }
        }
      }

      for (const cc of cloudConvs) {
        const row = cc as {
          id: string;
          title?: string | null;
          preview?: string | null;
          summary?: string | null;
          created_at?: string | null;
          updated_at?: string | null;
        };
        const cloudPreview = row.preview?.trim() || row.title?.trim() || '';
        const cloudSummary = row.summary ?? undefined;
        const existing = localMap.get(row.id);

        if (!existing) {
          const convMsgs = msgsByConv.get(row.id) || [];
          const preview = cloudPreview || convMsgs[0]?.content?.slice(0, 100) || 'Conversation';
          localMap.set(row.id, {
            id: row.id,
            startedAt: new Date(row.created_at || Date.now()),
            updatedAt: new Date(row.updated_at || Date.now()),
            preview,
            messageCount: convMsgs.length,
            messages: convMsgs,
            summary: cloudSummary || undefined,
          });
        } else {
          const cloudUpdatedMs = row.updated_at ? new Date(row.updated_at).getTime() : 0;
          const localUpdatedMs = new Date(existing.updatedAt).getTime();
          if (cloudUpdatedMs > localUpdatedMs) {
            const cloudMsgs = msgsByConv.get(row.id);
            const nextMsgs = msgFetchOk && cloudMsgs && cloudMsgs.length > 0 ? cloudMsgs : existing.messages;
            localMap.set(row.id, {
              ...existing,
              updatedAt: new Date(row.updated_at || existing.updatedAt),
              preview: cloudPreview || existing.preview,
              summary: cloudSummary ?? existing.summary,
              messages: nextMsgs,
              messageCount: nextMsgs.length,
            });
          } else if (
            cloudPreview &&
            (!existing.preview || existing.preview === 'New conversation' || existing.preview === 'Conversation')
          ) {
            localMap.set(row.id, {
              ...existing,
              preview: cloudPreview,
              summary: existing.summary ?? cloudSummary,
            });
          }
        }
      }

      const merged = Array.from(localMap.values())
        .filter((c) => !c.isTemporary)
        .sort((a, b) => new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime());
      await writeConversationsRaw(scope, JSON.stringify(merged));
      return isCurrentChatHistoryScope(scope) ? merged : [];
    } catch (err) {
      console.warn('Cross-device conversation sync failed; preserving local cache:', err);
      return local;
    }
  };

  const promise = runSync().finally(() => {
    if (inFlightCloudSyncByScope.get(key) === promise) {
      inFlightCloudSyncByScope.delete(key);
    }
  });
  inFlightCloudSyncByScope.set(key, promise);
  return promise;
}

export const loadConversation = async (id: string, scope?: ChatHistoryScope | null): Promise<Conversation | null> => {
  try {
    const conversations = await loadConversations(scope);
    return conversations.find(c => c.id === id) || null;
  } catch (error) {
    console.error('Failed to load conversation:', error);
  }
  return null;
};

export const saveConversation = async (
  conversation: Conversation, notify: boolean = true, expectedScope?: ChatHistoryScope | null,
): Promise<void> => {
  // `_incognito` protects normal in-mode saves.  The object marker protects
  // delayed callbacks that resolve after temporary mode has been closed.
  if (_incognito || conversation.isTemporary) return;
  const scope = await captureChatHistoryScope(expectedScope);
  if (!scope || !isCurrentChatHistoryScope(scope)) return;
  try {
    const conversations = await loadLocalConversations(scope);
    if (!isCurrentChatHistoryScope(scope)) return;
    const existingIndex = conversations.findIndex(c => c.id === conversation.id);

    if (existingIndex >= 0) {
      conversations[existingIndex] = conversation;
    } else {
      conversations.unshift(conversation);
    }

    const trimmed = conversations.slice(0, getMaxConversations());
    await writeConversationsRaw(scope, JSON.stringify(trimmed));

    if (notify && isCurrentChatHistoryScope(scope)) {
      window.dispatchEvent(new CustomEvent('conversation:updated'));
      void syncConversationToDb(conversation, scope);
    }
  } catch (error) {
    console.error('Failed to save conversation:', error);
    throw error;
  }
};


export const deleteConversation = async (id: string, expectedScope?: ChatHistoryScope | null): Promise<void> => {
  const scope = await captureChatHistoryScope(expectedScope);
  if (!scope) return;
  try {
    const conversations = await loadLocalConversations(scope);
    const filtered = conversations.filter(c => c.id !== id);
    await writeConversationsRaw(scope, JSON.stringify(filtered));
    try {
      if (!scope.userId || !scope.token || !isCurrentChatHistoryScope(scope)) return;
      // Deleting the authorized parent cascades to its messages.
      await supabase.from('conversations').delete().eq('id', id)
        .setHeader('Authorization', `Bearer ${scope.token}`);
    } catch (e) {
      console.warn('Cloud delete skipped:', e);
    }
  } catch (error) {
    console.error('Failed to delete conversation:', error);
    throw error;
  }
};

/**
 * Purge conversations older than `days` days from local storage.
 * Never deletes the currently active conversation.
 */
export const purgeConversationsByAge = async (days?: number, expectedScope?: ChatHistoryScope): Promise<void> => {
  const scope = await captureChatHistoryScope(expectedScope);
  if (!scope) return;
  try {
    const currentId = await getCurrentConversationId(scope);
    const cutoff = Date.now() - (days ?? getRetentionDays()) * 24 * 60 * 60 * 1000;
    const conversations = await loadLocalConversations(scope);
    const keep = conversations.filter(
      (c) => c.id === currentId || new Date(c.updatedAt).getTime() >= cutoff
    );
    if (keep.length < conversations.length) {
      await writeConversationsRaw(scope, JSON.stringify(keep));
    }
  } catch (error) {
    console.error('Failed to purge old conversations:', error);
  }
};

export const renameConversation = async (id: string, newTitle: string, expectedScope?: ChatHistoryScope | null): Promise<void> => {
  const scope = await captureChatHistoryScope(expectedScope);
  if (!scope) return;
  try {
    const conversations = await loadLocalConversations(scope);
    const index = conversations.findIndex(c => c.id === id);
    if (index >= 0) {
      conversations[index].preview = newTitle;
      conversations[index].updatedAt = new Date();
      await writeConversationsRaw(scope, JSON.stringify(conversations));
      try {
        if (!scope.userId || !scope.token || !isCurrentChatHistoryScope(scope)) return;
        await supabase
          .from('conversations')
          .update({ title: newTitle, preview: newTitle, updated_at: new Date().toISOString() })
          .eq('id', id)
          .setHeader('Authorization', `Bearer ${scope.token}`);
      } catch (e) {
        console.warn('Cloud rename skipped:', e);
      }
    }
  } catch (error) {
    console.error('Failed to rename conversation:', error);
    throw error;
  }
};


export const getCurrentConversationId = async (expectedScope?: ChatHistoryScope | null): Promise<string | null> => {
  try {
    const scope = await captureChatHistoryScope(expectedScope);
    if (!scope || !isCurrentChatHistoryScope(scope)) return null;
    const id = await readCurrentIdRaw(scope);
    return isCurrentChatHistoryScope(scope) ? id : null;
  } catch (error) {
    return null;
  }
};

export const setCurrentConversationId = async (id: string, expectedScope?: ChatHistoryScope | null): Promise<void> => {
  try {
    const scope = await captureChatHistoryScope(expectedScope);
    if (scope) await writeCurrentIdRaw(scope, id);
  } catch (error) {
    console.error('Failed to set current conversation:', error);
    throw error;
  }
};

export const createNewConversation = (options?: { temporary?: boolean }): Conversation => {
  const id = generateId();
  const now = new Date();
  const isTemp = options?.temporary ?? _incognito;
  return {
    id,
    startedAt: now,
    updatedAt: now,
    preview: '',
    messageCount: 0,
    messages: [],
    ...(isTemp ? { isTemporary: true as const } : {}),
  };
};

export const getConversationPreview = (messages: Message[]): string => {
  const firstUserMessage = messages.find(m => m.role === 'user');
  if (firstUserMessage) {
    return firstUserMessage.content.length > 50
      ? firstUserMessage.content.substring(0, 50) + '...'
      : firstUserMessage.content;
  }
  return 'New conversation';
};

// Format relative time
export const formatRelativeTime = (date: Date): string => {
  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  const diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));

  if (diffDays === 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  if (diffDays < 7) return `${diffDays} days ago`;
  if (diffDays < 30) return `${Math.floor(diffDays / 7)} weeks ago`;
  return date.toLocaleDateString();
};

// Placeholder responses from the Gurus
export const guruResponses: string[] = [
  "When you are in a beautiful state, you don't just experience life - you become life itself. The separation between you and existence dissolves.",
  "The mind that suffers is the mind that resists what is. Acceptance is not resignation - it is awakening to the present moment.",
  "Your thoughts are not you. They are clouds passing through the sky of consciousness. Watch them, but do not become them.",
  "The heart that is connected feels no isolation. In connection, there is no suffering. In disconnection lies all pain.",
  "Every conflict outside is a reflection of conflict within. When inner peace dawns, outer peace follows naturally.",
  "The beautiful state is not something to achieve - it is what remains when the suffering state is seen through.",
  "When you stop fighting with life, life starts flowing through you. This is the secret of effortless living.",
  "Consciousness is not something you have - it is what you are. Realize this, and the search ends.",
  "The greatest gift you can give another is your own beautiful state. From this state, all right action flows.",
  "Suffering is not what happens to you - it is your relationship with what happens. Transform the relationship, transform the experience.",
];

export const getPlaceholderResponse = (): string => {
  const randomIndex = Math.floor(Math.random() * guruResponses.length);
  return guruResponses[randomIndex];
};
