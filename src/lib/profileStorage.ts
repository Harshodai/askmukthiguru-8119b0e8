/**
 * Local profile storage with backend sync support.
 */
import { supabase } from "@/integrations/supabase/client";
import { BACKEND_URL } from './backendUrl';
import { clearMeditationResume } from './meditationResume';

export type GuruTone = 'gentle' | 'direct' | 'poetic';
export type ThemePreference = 'light' | 'dark' | 'system';
export type FamiliarityLevel = 'seeker' | 'practitioner' | 'advanced';

/** What the seeker did right before opening the chat. */
export type PrePracticeAnswer = 'soul_sync' | 'serene_mind' | 'both' | 'none';

export interface PrePracticeEntry {
  answer: PrePracticeAnswer;
  at: string; // ISO timestamp
}

export interface PrePracticeLog {
  /** Running counters for quick analytics. */
  counts: {
    soul_sync: number;
    serene_mind: number;
    both: number;
    none: number;
  };
  /** Most recent answer (for greeting personalisation). */
  lastAnswer: PrePracticeAnswer | null;
  lastAnsweredAt: string | null;
  /** Bounded history (last 50 entries) for trend insights. */
  history: PrePracticeEntry[];
}

export interface UserProfile {
  id: string;
  displayName: string;
  avatarDataUrl: string | null; // base64 data URL (kept small, validated)
  avatarUrl?: string | null; // Remote URL (e.g. Google profile photo)
  bio: string;
  /** ISO code of one of the 22 scheduled Indic languages + English */
  preferredLanguage: string;
  guruTone: GuruTone;
  familiarityLevel?: FamiliarityLevel;
  theme: ThemePreference;
  ttsEnabled: boolean;
  /** Auto-play guru responses aloud after streaming completes. */
  voiceAutoplay?: boolean;
  ttsRate: number; // 0.5–1.5
  /** Preferred Sarvam Mayura TTS voice */
  preferredVoice: string;
  /** Preferred speaker voice used by Voice Mode. */
  speaker?: string;
  meditationReminders: boolean;
  reminderTimeMinutes: number; // minutes since midnight
  prePracticeLog: PrePracticeLog;
  createdAt: Date;
  updatedAt: Date;
}

const EMPTY_PRE_PRACTICE_LOG: PrePracticeLog = {
  counts: { soul_sync: 0, serene_mind: 0, both: 0, none: 0 },
  lastAnswer: null,
  lastAnsweredAt: null,
  history: [],
};

const PROFILE_KEY = 'askmukthiguru_profile';
const MAX_AVATAR_BYTES = 200 * 1024; // 200KB cap to avoid quota issues

const generateId = (): string => {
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

export const createDefaultProfile = (): UserProfile => {
  const now = new Date();
  return {
    id: generateId(),
    displayName: 'Seeker',
    avatarDataUrl: null,
    bio: '',
    preferredLanguage: 'en',
    guruTone: 'gentle',
    familiarityLevel: 'seeker',
    theme: 'system',
    ttsEnabled: false,
    voiceAutoplay: false,
    ttsRate: 0.9,
    preferredVoice: 'priya',
    meditationReminders: false,
    reminderTimeMinutes: 7 * 60, // 7:00 AM
    prePracticeLog: { ...EMPTY_PRE_PRACTICE_LOG, counts: { ...EMPTY_PRE_PRACTICE_LOG.counts }, history: [] },
    createdAt: now,
    updatedAt: now,
  };
};

/** Shared sentinel for the default display name — used to detect un-seeded profiles. */
export const DEFAULT_DISPLAY_NAME = 'Seeker';

/**
 * Remove profile from localStorage (used on sign-out).
 * Also purges the Serene Mind mid-session resume payload so a different user
 * on a shared device never sees the previous user's session (P1-FE-15).
 */
export const clearProfile = (): void => {
  try {
    localStorage.removeItem(PROFILE_KEY);
  } catch {
    // ignore
  }
  clearMeditationResume();
};

/**
 * Remove account-bound profile details at an auth boundary while keeping the
 * small set of browser-level preferences that should survive account changes.
 * Profile data is local-only here; do not sync this reset to the account being
 * signed out.
 */
export const clearAccountBoundProfileData = (): void => {
  try {
    const raw = localStorage.getItem(PROFILE_KEY);
    if (!raw) return;

    const profile = JSON.parse(raw) as Partial<UserProfile>;
    const alreadyCleared = profile.displayName === DEFAULT_DISPLAY_NAME
      && profile.avatarDataUrl == null
      && profile.avatarUrl == null
      && profile.bio === ''
      && profile.guruTone === 'gentle'
      && profile.familiarityLevel === 'seeker'
      && profile.ttsEnabled === false
      && profile.voiceAutoplay === false
      && profile.ttsRate === 0.9
      && profile.preferredVoice === 'priya'
      && profile.speaker == null
      && profile.meditationReminders === false
      && profile.reminderTimeMinutes === 7 * 60
      && profile.prePracticeLog?.lastAnswer == null
      && profile.prePracticeLog?.lastAnsweredAt == null
      && profile.prePracticeLog?.history?.length === 0
      && profile.prePracticeLog?.counts?.soul_sync === 0
      && profile.prePracticeLog?.counts?.serene_mind === 0
      && profile.prePracticeLog?.counts?.both === 0
      && profile.prePracticeLog?.counts?.none === 0;
    if (alreadyCleared) return;

    const fresh = createDefaultProfile();
    const safeProfile: UserProfile = {
      ...fresh,
      avatarUrl: null,
      preferredLanguage: typeof profile.preferredLanguage === 'string' ? profile.preferredLanguage : 'en',
      theme: profile.theme === 'dark' || profile.theme === 'light' ? profile.theme : 'system',
    };
    localStorage.setItem(PROFILE_KEY, JSON.stringify(safeProfile));
    window.dispatchEvent(new CustomEvent('profile:updated', { detail: safeProfile }));
  } catch {
    // Storage may be unavailable or contain invalid data; sign-out must proceed.
    try { localStorage.removeItem(PROFILE_KEY); } catch { /* best effort */ }
  }
};


const MAX_HISTORY = 50;

/**
 * Record a pre-chat practice answer and return the updated profile.
 * Pure storage helper — no UI side-effects.
 */
export const recordPrePractice = (answer: PrePracticeAnswer): UserProfile => {
  const current = loadProfile();
  const log: PrePracticeLog = current.prePracticeLog ?? {
    ...EMPTY_PRE_PRACTICE_LOG,
    counts: { ...EMPTY_PRE_PRACTICE_LOG.counts },
    history: [],
  };
  const at = new Date().toISOString();
  const nextCounts = { ...log.counts, [answer]: (log.counts[answer] ?? 0) + 1 };
  const nextHistory = [...log.history, { answer, at }].slice(-MAX_HISTORY);
  const nextLog: PrePracticeLog = {
    counts: nextCounts,
    lastAnswer: answer,
    lastAnsweredAt: at,
    history: nextHistory,
  };
  const next: UserProfile = { ...current, prePracticeLog: nextLog, updatedAt: new Date() };
  saveProfile(next);
  return next;
};

/**
 * Derive lightweight intelligence from the pre-practice log.
 * Used to personalise the greeting and surface gentle nudges.
 */
export interface PrePracticeInsights {
  totalPrepared: number; // soul_sync + serene_mind + both
  totalAsked: number;
  preparedRate: number; // 0..1
  favourite: 'soul_sync' | 'serene_mind' | null;
  streakPrepared: number; // consecutive recent answers that weren't "none"
  encouragement: string;
}

export const derivePrePracticeInsights = (
  log: PrePracticeLog | undefined,
): PrePracticeInsights => {
  const safe = log ?? EMPTY_PRE_PRACTICE_LOG;
  const { soul_sync, serene_mind, both, none } = safe.counts;
  const totalPrepared = soul_sync + serene_mind + both;
  const totalAsked = totalPrepared + none;
  const preparedRate = totalAsked === 0 ? 0 : totalPrepared / totalAsked;

  const ssWeight = soul_sync + both;
  const smWeight = serene_mind + both;
  let favourite: PrePracticeInsights['favourite'] = null;
  if (ssWeight > smWeight) favourite = 'soul_sync';
  else if (smWeight > ssWeight) favourite = 'serene_mind';

  let streakPrepared = 0;
  for (let i = safe.history.length - 1; i >= 0; i -= 1) {
    if (safe.history[i].answer === 'none') break;
    streakPrepared += 1;
  }

  let encouragement = 'A calm mind listens more clearly. Take a breath before we begin.';
  if (totalAsked === 0) {
    encouragement = 'Welcome, dear seeker. A short practice before we talk deepens every word.';
  } else if (streakPrepared >= 5) {
    encouragement = `Consistent practice log — ${streakPrepared} sessions recorded in a row.`;
  } else if (preparedRate >= 0.6) {
    encouragement = 'You arrive ready. Let us begin where you are.';
  } else if (preparedRate > 0 && preparedRate < 0.3) {
    encouragement = 'Even one minute of stillness changes the conversation. Try a quick practice.';
  }

  return { totalPrepared, totalAsked, preparedRate, favourite, streakPrepared, encouragement };
};

export const loadProfile = (): UserProfile => {
  try {
    const raw = localStorage.getItem(PROFILE_KEY);
    if (!raw) {
      const fresh = createDefaultProfile();
      saveProfile(fresh);
      return fresh;
    }
    const parsed = JSON.parse(raw);
    return {
      ...createDefaultProfile(),
      ...parsed,
      createdAt: new Date(parsed.createdAt),
      updatedAt: new Date(parsed.updatedAt),
    };
  } catch {
    return createDefaultProfile();
  }
};

/** Locales with actual UI translations (src/locales/*.json). Others fall back to English chrome. */
const UI_LOCALES = ['en', 'hi', 'te', 'kn', 'ta', 'mr', 'ml'] as const;

export const saveProfile = (profile: UserProfile, syncWithServer: boolean = true): void => {
  try {
    const next = { ...profile, updatedAt: new Date() };
    localStorage.setItem(PROFILE_KEY, JSON.stringify(next));
    window.dispatchEvent(new CustomEvent('profile:updated', { detail: next }));

    // Keep the i18n detector key + live UI language in lockstep with the profile.
    // The other ~20 answer-languages have no UI translations, so the chrome stays English.
    const uiLang = UI_LOCALES.includes(next.preferredLanguage as (typeof UI_LOCALES)[number])
      ? next.preferredLanguage
      : 'en';
    localStorage.setItem('askmukthiguru_profile.preferredLanguage', uiLang);
    // Dynamic import avoids an import cycle (i18n → react-i18next) and keeps this
    // module usable in non-React contexts/tests.
    void import('@/i18n').then(({ setLocale }) => setLocale(uiLang)).catch(() => {
      // UI locale sync remains best-effort here; the profile value is already persisted.
    });

    if (syncWithServer) {
      syncProfileToServer(next);
    }
  } catch (err) {
    console.error('Failed to save profile', err);
  }
};

/**
 * Sync the local profile to the backend.
 */
// Backend /api/profile lives on the FastAPI server. In Lovable preview /
// production it isn't reachable, so we skip the round-trip there.
const HAS_CUSTOM_BACKEND = Boolean(BACKEND_URL);

export const syncProfileToServer = async (profile: UserProfile) => {
  if (!HAS_CUSTOM_BACKEND) return;
  try {
    const { data: { session } } = await supabase.auth.getSession();
    if (!session) return;

    const response = await fetch(`${BACKEND_URL}/api/profile`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${session.access_token}`
      },
      body: JSON.stringify({
        preferred_language: profile.preferredLanguage,
        codemix_preference: profile.preferredLanguage !== 'en', // Simple heuristic
        topics_of_interest: profile.prePracticeLog?.history?.map(h => h.answer).filter(a => a !== 'none') || []
      })
    });

    if (!response.ok) {
      console.warn('Backend profile sync failed');
    }
  } catch (err) {
    console.error('Profile sync error:', err);
  }
};

/**
 * Fetch profile from server and merge with local.
 * Also syncs display name / avatar from Supabase auth metadata so OAuth users
 * (Google, etc.) always see their real name even without a backend.
 */
let profileFetchInFlight: Promise<UserProfile | null> | null = null;

// Every useProfile() mount calls this on load; with ~10 mounted components the
// live site sent ~17 identical GET /api/profile requests per page load
// (2026-11-19). Callers that arrive while a fetch is running share it.
export const fetchProfileFromServer = (): Promise<UserProfile | null> => {
  profileFetchInFlight ??= fetchProfileFromServerOnce().finally(() => {
    profileFetchInFlight = null;
  });
  return profileFetchInFlight;
};

const fetchProfileFromServerOnce = async (): Promise<UserProfile | null> => {
  // ── Step 1: Sync from Supabase auth user_metadata (works without backend) ──
  try {
    const { data: { session } } = await supabase.auth.getSession();
    const user = session?.user;
    if (user) {
      const meta = user.user_metadata ?? {};
      const metaName: string = meta.full_name || meta.name || '';
      const metaAvatar: string = meta.avatar_url || meta.picture || '';
      const current = loadProfile();
      const patch: Partial<UserProfile> = {};
      if (metaName && (current.displayName === 'Seeker' || current.displayName === '')) {
        patch.displayName = metaName.trim().slice(0, 40);
      }
      if (metaAvatar && !current.avatarDataUrl && !current.avatarUrl) {
        patch.avatarUrl = metaAvatar;
      }
      if (Object.keys(patch).length > 0) {
        saveProfile({ ...current, ...patch }, false);
      }
    }
  } catch { /* non-fatal */ }

  // ── Step 2: Sync from backend API (only if backend is configured) ──
  if (!HAS_CUSTOM_BACKEND) return null;
  try {
    const { data: { session } } = await supabase.auth.getSession();
    if (!session) return null;

    const response = await fetch(`${BACKEND_URL}/api/profile`, {
      headers: {
        'Authorization': `Bearer ${session.access_token}`
      },
      // Unbounded fetch here stalled the post-sign-in redirect for the full
      // 15s AuthPage watchdog whenever the backend was cold/unreachable
      // (reproduced live 2026-09-19: Railway backend slow to respond).
      // This call is a best-effort profile sync, not required for sign-in.
      signal: AbortSignal.timeout(5000),
    });

    const contentType = response.headers.get('content-type') ?? '';
    if (response.ok && contentType.includes('application/json')) {
      const serverProfile = await response.json();
      const current = loadProfile();

      // ONLY overwrite if the local language is 'en' (default) or matches the server language,
      // which preserves any active non-english language choices made by the user or auto-detected.
      const shouldUpdateLang = current.preferredLanguage === 'en' || current.preferredLanguage === serverProfile.preferred_language;

      // Merge server fields into local profile
      const merged: UserProfile = {
        ...current,
        preferredLanguage: shouldUpdateLang ? (serverProfile.preferred_language as string) : current.preferredLanguage,
        // Map other fields as needed
      };

      saveProfile(merged, false); // Save locally but don't loop back to server
      return merged;
    }
  } catch (err) {
    console.error('Fetch profile error:', err);
  }
  return loadProfile();
};

export const updateProfile = (patch: Partial<UserProfile>): UserProfile => {
  const current = loadProfile();
  const next = { ...current, ...patch, updatedAt: new Date() };
  saveProfile(next);
  return next;
};

export const resetProfile = (): UserProfile => {
  const fresh = createDefaultProfile();
  saveProfile(fresh);
  return fresh;
};

/**
 * Validate an uploaded avatar file.
 * - Must be image/* mime
 * - Must be under MAX_AVATAR_BYTES once base64-encoded
 */
export const readAvatarFile = (file: File): Promise<string> =>
  new Promise((resolve, reject) => {
    if (!file.type.startsWith('image/')) {
      reject(new Error('Please select an image file.'));
      return;
    }
    if (file.size > MAX_AVATAR_BYTES) {
      reject(new Error('Image too large. Please choose one under 200KB.'));
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const result = reader.result;
      if (typeof result !== 'string') {
        reject(new Error('Could not read image.'));
        return;
      }
      resolve(result);
    };
    reader.onerror = () => reject(new Error('Could not read image.'));
    reader.readAsDataURL(file);
  });

export interface ExportBundle {
  profile: UserProfile;
  conversations: unknown;
  meditationSessions: unknown;
  exportedAt: string;
  version: 1;
}

export const exportAllData = (): ExportBundle => {
  const conversations = JSON.parse(
    localStorage.getItem('askmukthiguru_conversations') || '[]',
  );
  const meditationSessions = JSON.parse(
    localStorage.getItem('askmukthiguru_meditation_sessions') || '[]',
  );
  return {
    profile: loadProfile(),
    conversations,
    meditationSessions,
    exportedAt: new Date().toISOString(),
    version: 1,
  };
};

export const deleteAllData = (): void => {
  const keys = [
    'askmukthiguru_profile',
    'askmukthiguru_conversations',
    'askmukthiguru_current_conversation',
    'askmukthiguru_chat_history',
    'askmukthiguru_meditation_sessions',
  ];
  keys.forEach((k) => localStorage.removeItem(k));
  window.dispatchEvent(new CustomEvent('profile:updated'));
};

export const getInitials = (name: string): string => {
  const trimmed = name.trim();
  // Guests keep the default name; '' lets callers show the neutral User icon instead of "SE"
  // (faculty review 2026-12-08).
  if (!trimmed || trimmed === DEFAULT_DISPLAY_NAME) return '';
  const parts = trimmed.split(/\s+/);
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
};
