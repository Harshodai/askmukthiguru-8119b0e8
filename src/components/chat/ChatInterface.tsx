import { useState, useRef, useEffect, useCallback, useMemo, Suspense, useDeferredValue, startTransition } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { Send, AlertCircle, Sprout, Share2, BookOpen, RefreshCw, Square, X } from 'lucide-react';
import { useSearchParams } from 'react-router-dom';

import {
  Message,
  Conversation,
  generateId,
  saveConversation,
  loadConversation,
  loadConversations,
  createNewConversation,
  getConversationPreview,
  getCurrentConversationId,
  setCurrentConversationId,
  setIncognitoMode,
  isIncognitoMode,
  deleteConversation,
} from '@/lib/chatStorage';
import type { MessageError, MessageErrorKind } from '@/lib/chatStorage';
import {
  getCachedChatHistoryScope,
  isCurrentChatHistoryScope,
  scopedChatKey,
  useChatHistoryGeneration,
  type ChatHistoryScope,
} from '@/lib/chatHistoryScope';
import { useAnswerAnnouncement } from '@/lib/answerAnnouncement';
import { focusWhenFree } from '@/lib/focusWhenFree';
import { chatErrorBus } from '@/lib/chatErrorBus';
import { buildGreeting, buildGreetingSubline } from '@/lib/greeting';
import { useVisitContext } from '@/hooks/useVisitContext';
import { useTranslation } from 'react-i18next';
import { changeUiLanguage } from '@/i18n';
import {
  CHAT_MAX_ATTACHMENTS,
  CHAT_MAX_SINGLE_ATTACHMENT_BYTES,
  CHAT_MAX_TOTAL_ATTACHMENT_BYTES,
  formatMegabytes,
} from '@/lib/chat/attachmentLimits';
import { telemetryEvents } from '@/lib/telemetryEvents';
import { ChatErrorBanner } from './ChatErrorBanner';
import { BACKEND_URL } from '@/lib/backendUrl';
import { buildMessageError } from '@/lib/chat/errors';
import { isPushPromptEligible } from '@/lib/chat/pushEligibility';
import { AiTransparencyBanner } from '@/components/compliance/AiTransparencyBanner';
import { MoodBanner } from '@/components/mood/MoodBanner';
import { MemoryConsentBanner } from './MemoryConsentBanner';
import { MemorySettingsModal } from './MemorySettingsModal';
import { PersonalizeTeachingModal, type PersonalizeModalMode } from './PersonalizeTeachingModal';
import { memoryApi } from '@/lib/memoryApi';
import { hapticAudio } from '@/lib/audio/hapticAudio';


import { derivePrePracticeInsights } from '@/lib/profileStorage';
import { sendMessage, sendMessageStreaming, uploadChatAttachment, MessagePayload, StreamChunk, generateConversationTitle, queueMemoryExtraction, setLanguage as setAILanguage, ProactiveSereneMindTrigger, getAIConfig } from '@/lib/aiService';
import {
  PERSONALIZE_TEACHING_PROMPT,
  personalizeTeachingEnabled,
  type PersonalizeTeachingRef,
} from '@/lib/chat/personalize';
import type { BackendMetadata, LiveLogisticsEvent, GuidancePlan, AnswerEvidence, GroundingState, TeachingPreview } from '@/lib/chat/types';
import { FrameBatchedStreamBuffer } from '@/lib/streaming/FrameBatchedStreamBuffer';
import {
  computeComposerReservePx,
  computeRevealAnswerScrollTop,
  computeScrollFabBottomPx,
  isScrollerNearBottom,
} from '@/lib/chat/scrollControl';
import { supabase } from '@/integrations/supabase/client';
import { getLastCompletedMeditationTimestamp, loadMeditationSessions } from '@/lib/meditationStorage';
import { hashMessages, getCachedResponse, setCachedResponse, clearResponseCache } from '@/lib/responseCache';
import { resolveResumeAnchor } from '@/lib/resumeScroll';
import { ChatMessage, LazyWisdomCardGenerator } from './ChatMessage';
import { ChatHeader } from './ChatHeader';
import { TeacherGuidancePanel } from './TeacherGuidancePanel';
import type { Citation, ResponsePreferences } from '@/lib/chat/types';
import { shouldGateSereneMind } from '@/lib/chat/sereneMindGating';
import { teachingPreviewsFromCitations, resolveTeachingPreview } from '@/lib/chat/teachingPreview';
import { DEFAULT_RESPONSE_PREFERENCES, loadResponsePreferences, saveResponsePreferences, clearResponsePreferences } from '@/lib/chat/responsePreferences';
import { ScrollToBottomFab } from './ScrollToBottomFab';
import { MobileConversationSheet } from './MobileConversationSheet';
import { DesktopSidebar, useSidebarCollapsed } from './DesktopSidebar';
import { LanguageSelector, LANGUAGES } from './LanguageSelector';
import { DailyTeaching } from './DailyTeaching';
import gurusPhoto from '@/assets/gurus-photo.jpg';
import { ConversationSourcesPanel } from './ConversationSourcesPanel';
import { sourceIdentity, structuredDisplayCitations } from '@/lib/chat/displayCitations';
import { ThinkingPills, type PipelineStep, mapStatusToLabel, mapNodeToLabel } from './ThinkingPills';
import { QueuedMessagesTray, type QueuedMessage } from './QueuedMessagesTray';
import { decideSubmit, isDuplicateSubmit, resolveTurnFiles } from '@/lib/chat/submitGuard';
import { useThinkingStatus } from '@/hooks/useThinkingStatus';
import { useSpeechRecognition } from '@/hooks/useSpeechRecognition';
import { useTextToSpeech, unlockAudioPlayback } from '@/hooks/useTextToSpeech';
import { useProfile } from '@/hooks/useProfile';
import { useChatShortcuts } from '@/hooks/useChatShortcuts';
import { useChatCapabilities } from '@/hooks/useChatCapabilities';
import { useSwipeGesture } from '@/hooks/useSwipeGesture';
import { useToast } from '@/hooks/use-toast';
import { ToastAction } from '@/components/ui/toast';
import { useSereneMind } from '@/components/common/SereneMindProvider';
import { GuidedMeditationFlow } from '@/components/meditation/GuidedMeditationFlow';
import React from 'react';
import { createPortal } from 'react-dom';
import { ComprehensionFeedback } from './ComprehensionFeedback';
import { MessageList } from './MessageList';
import { SlashCommandMenu, type SlashCommandId } from './SlashCommandMenu';
import { downloadConversationAsMarkdown } from '@/lib/exportConversation';
import { useDailyTeaching } from '@/hooks/useDailyTeaching';
import { useAssistants } from '@/hooks/useAssistants';
import { ChatComposer } from './ChatComposer';
import { QuotaAuthPrompt } from './QuotaAuthPrompt';
import { QuotaCounter } from './QuotaCounter';
import { useAutoTranslate } from '@/hooks/useAutoTranslate';

import { buildPersonalisedWelcome } from './ChatHelpers';
import { VoiceModeModal } from './VoiceModeModal';
import { useVoiceConversation, type VoiceStreamHandlers } from '@/hooks/useVoiceConversation';
import { SentenceAccumulator } from '@/lib/audio/spokenTextNormalizer';

// ── Suggested starter prompt-cards (ChatGPT-style, spiritually themed) ──
import { Flower2, Heart as HeartIcon, Compass } from 'lucide-react';
import { Sheet, SheetContent, SheetHeader, SheetTitle, SheetDescription, SheetFooter } from '@/components/ui/sheet';
import { Button } from '@/components/ui/button';
import { useIsMobile } from '@/hooks/use-mobile';
import { TEACHERS_DISPLAY_NAME } from '@/lib/greetingConstants';

const STARTER_CARDS = [
  { id: 'reflect', icon: Compass, eyebrowKey: 'chat.starterCards.reflect.eyebrow', promptKey: 'chat.starterCards.reflect.prompt' },
  { id: 'meditate', icon: Flower2, eyebrowKey: 'chat.starterCards.meditate.eyebrow', promptKey: 'chat.starterCards.meditate.prompt' },
  { id: 'heal', icon: HeartIcon, eyebrowKey: 'chat.starterCards.heal.eyebrow', promptKey: 'chat.starterCards.heal.prompt' },
  { id: 'learn', icon: BookOpen, eyebrowKey: 'chat.starterCards.learn.eyebrow', promptKey: 'chat.starterCards.learn.prompt' },
] as const;

const STARTER_SUGGESTIONS = STARTER_CARDS.map((c) => c.promptKey);

const PASTE_ATTACHMENT_THRESHOLD = 8000;

const TEACHING_BANNER_KEY = 'dismissed-teaching-banner';
// sessionStorage can throw (private mode, blocked storage): the banner then shows again
// on the next page load, and the component state still hides it for this one.
const isTeachingBannerDismissed = (): boolean => {
  try {
    return sessionStorage.getItem(TEACHING_BANNER_KEY) === 'true';
  } catch {
    return false;
  }
};
const dismissTeachingBanner = (): void => {
  try {
    sessionStorage.setItem(TEACHING_BANNER_KEY, 'true');
  } catch {
    // storage unavailable: dismissed for this page load only
  }
};

/**
 * Text to read aloud for a guru message. Teaching answers keep the teacher's words in the
 * citation card and may leave `content` empty, so fall back to the cited quote.
 */
const speakableMessageText = (message?: Message): string => {
  if (!message || message.role !== 'guru') return '';
  const content = message.content?.trim();
  if (content) return message.content;
  const citation = message.citations?.[0];
  const segments = (citation?.quoteSegments ?? []).filter((segment) => segment.trim());
  return (segments.length > 0 ? segments.join(' ') : citation?.quote || citation?.textSnippet || '').trim();
};

export const ChatInterface = () => {
  const generation = useChatHistoryGeneration();
  return <ScopedChatInterface key={generation} historyScope={getCachedChatHistoryScope()} />;
};

const ScopedChatInterface = ({ historyScope }: { historyScope: ChatHistoryScope | null }) => {
  const checkpointKey = historyScope && scopedChatKey(historyScope, 'askmukthiguru_stream_checkpoint');
  const { toast } = useToast();
  const { capabilities: chatCapabilities } = useChatCapabilities();
  const { greetingContext } = useVisitContext();
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();
  const [currentConversation, setCurrentConversation] = useState<Conversation | null>(null);
  const [isIncognito, setIsIncognito] = useState(false);
  const [isHandsFreeVoice, setIsHandsFreeVoice] = useState(false);
  const [hasAuthenticatedSession, setHasAuthenticatedSession] = useState(false);
  useEffect(() => {
    let disposed = false;
    const syncAuth = async () => {
      try {
        const { data } = await supabase.auth.getSession();
        if (!disposed) setHasAuthenticatedSession(Boolean(data?.session?.user));
      } catch {
        // Fallback for mocked/offline auth
      }
    };
    void syncAuth();
    const sub = typeof supabase?.auth?.onAuthStateChange === 'function'
      ? supabase.auth.onAuthStateChange((_event, session) => {
          if (!disposed) setHasAuthenticatedSession(Boolean(session?.user));
        })
      : null;
    return () => {
      disposed = true;
      sub?.data?.subscription?.unsubscribe();
    };
  }, []);

  const [memoryConsent, setMemoryConsent] = useState<boolean | null>(null);
  const [memorySettingsOpen, setMemorySettingsOpen] = useState(false);

  useEffect(() => {
    if (!hasAuthenticatedSession || isIncognito) {
      setMemoryConsent(null);
      return;
    }
    let disposed = false;
    memoryApi
      .hasConsent()
      .then((granted) => {
        if (!disposed) setMemoryConsent(granted);
      })
      .catch(() => {
        // Non-fatal: offline or unconfigured
      });
    return () => {
      disposed = true;
    };
  }, [hasAuthenticatedSession, isIncognito]);

  const [quotaExceeded, setQuotaExceeded] = useState(false);
  const [conversationContextExhausted, setConversationContextExhausted] = useState(false);
  const [quotaMeta, setQuotaMeta] = useState<{ remaining?: number; totalLimit?: number; retryAfterSeconds?: number }>({});
  const [responsePreferences, setResponsePreferences] = useState<ResponsePreferences>(() => loadResponsePreferences());
  const updateResponsePreferences = useCallback((next: ResponsePreferences) => {
    setResponsePreferences(next);
    saveResponsePreferences(next);
  }, []);
  const resetResponsePreferences = useCallback(() => {
    clearResponsePreferences();
    setResponsePreferences({ ...DEFAULT_RESPONSE_PREFERENCES });
  }, []);
  const [messages, setMessages] = useState<Message[]>([]);
  const [sourcesPanelOpen, setSourcesPanelOpen] = useState(false);
  const [sourcesFilterMessageId, setSourcesFilterMessageId] = useState<string | null>(null);
  const [selectedSourceUrl, setSelectedSourceUrl] = useState<string | null>(null);
  const [showPersonalizeModal, setShowPersonalizeModal] = useState(false);
  const [personalizeModalMode, setPersonalizeModalMode] = useState<PersonalizeModalMode>('auth_required');
  const sourceVisibleMessages = useMemo(() => messages.map((message) => {
    return {
      id: message.id,
      role: message.role,
      citations: structuredDisplayCitations(message),
    };
  }), [messages]);
  const uniqueSourcesCount = useMemo(() => {
    const set = new Set<string>();
    for (const m of sourceVisibleMessages) {
      if (m.role !== 'guru') continue;
      for (const citation of m.citations) {
        const identity = sourceIdentity(citation);
        if (identity) set.add(identity);
      }
    }
    return set.size;
  }, [sourceVisibleMessages]);
  const jumpToMessage = useCallback((id: string) => {
    const el = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`);
    if (!el) return;
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    el.classList.add('ring-2', 'ring-ojas/60', 'ring-offset-2', 'ring-offset-background', 'transition');
    window.setTimeout(() => {
      el.classList.remove('ring-2', 'ring-ojas/60', 'ring-offset-2', 'ring-offset-background');
    }, 1800);
  }, []);
  const handleCitationClick = useCallback((messageId: string, citationIndex: number) => {
    const citation = sourceVisibleMessages.find((m) => m.id === messageId)?.citations?.[citationIndex];
    const identity = sourceIdentity(citation);
    if (!identity) return;
    setSourcesFilterMessageId(messageId);
    setSelectedSourceUrl(identity);
    setSourcesPanelOpen(true);
  }, [sourceVisibleMessages]);
  // Keyboard shortcut: "s" opens/closes the Sources panel (skips when typing).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 's' && e.key !== 'S') return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
      e.preventDefault();
      setSourcesPanelOpen((v) => !v);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);


  const [inputValue, setInputValue] = useState('');
  const [attachedFiles, setAttachedFiles] = useState<{ id: string; name: string; content: string }[]>([]);

  const handleAddFile = useCallback(async (file: File | { name: string; content: string }): Promise<boolean> => {
    if (!historyScope || !isCurrentChatHistoryScope(historyScope)) return false;
    if (attachedFiles.length >= CHAT_MAX_ATTACHMENTS) {
      toast({
        title: t('chat.attachmentTooLarge'),
        description: t('chat.attachmentMaxFiles', 'You can upload a maximum of {{max}} files.', { max: CHAT_MAX_ATTACHMENTS }),
        variant: "destructive"
      });
      return false;
    }

    let name: string;
    let content: string;
    if (!('content' in file)) {
      const processed = await uploadChatAttachment(file, getAIConfig().language || 'en', historyScope ?? undefined);
      if (!historyScope || !isCurrentChatHistoryScope(historyScope)) return false;
      name = file.name;
      content = processed.attachment_context;
    } else {
      name = file.name;
      content = file.content;
    }

    const currentSize = attachedFiles.reduce((sum, f) => sum + f.content.length, 0);
    if (content.length > CHAT_MAX_SINGLE_ATTACHMENT_BYTES) {
      toast({
        title: t('chat.attachmentTooLarge'),
        description: t('chat.attachmentSingleLimit', 'Each extracted attachment must be under {{size}}.', { size: formatMegabytes(CHAT_MAX_SINGLE_ATTACHMENT_BYTES) }),
        variant: 'destructive',
      });
      return false;
    }
    if (currentSize + content.length > CHAT_MAX_TOTAL_ATTACHMENT_BYTES) {
      toast({
        title: t('chat.attachmentTooLarge'),
        description: t('chat.attachmentTotalLimit', 'Total attachment context cannot exceed {{size}}.', { size: formatMegabytes(CHAT_MAX_TOTAL_ATTACHMENT_BYTES) }),
        variant: "destructive"
      });
      return false;
    }
    setAttachedFiles(prev => [
      ...prev,
      {
        id: crypto.randomUUID(),
        name,
        content,
      }
    ]);
    return true;
  }, [attachedFiles, historyScope, t, toast]);

  const handleRemoveFile = useCallback((id: string) => {
    setAttachedFiles(prev => prev.filter(f => f.id !== id));
  }, []);

  const [isTyping, setIsTyping] = useState(false);
  const [isStreaming, setIsStreaming] = useState(false);
  const [streamingMessageId, setStreamingMessageId] = useState<string | undefined>();
  const [streamingContent, setStreamingContent] = useState<string>('');
  const deferredStreamingContent = useDeferredValue(streamingContent);
  const rotatingThinkingLabel = useThinkingStatus(isStreaming, streamingContent.length > 0);
  // NEW-A11Y-6 (A11Y-13): one polite announcement per arrived answer.
  const answerAnnouncement = useAnswerAnnouncement(messages, isTyping || isStreaming);

  const { open: openSereneMind, setOnComplete: setSereneMindOnComplete } = useSereneMind();
  const [isAwaitingSereneMind, setIsAwaitingSereneMind] = useState(false);
  const [showMobileSheet, setShowMobileSheet] = useState(false);
  const [pendingStarterPreview, setPendingStarterPreview] = useState<string | null>(null);
  const isMobile = useIsMobile();
  const [voiceEnabled, setVoiceEnabled] = useState(false);
  const { profile, loading: profileLoading, update: updateProfile } = useProfile();
  const { selected } = useAssistants();
  const [ttsEnabled, setTtsEnabled] = useState(profile.ttsEnabled);
  const [inputFocused, setInputFocused] = useState(false);
  const [currentLanguage, setCurrentLanguage] = useState(profile.preferredLanguage);
  // Auto-translate: non-English user text → English before AI call
  const { translateToEnglish, isActive: translateActive } = useAutoTranslate({
    languageCode: currentLanguage,
    historyScope: historyScope ?? undefined,
  });
  const { isCollapsed: sidebarCollapsed, toggle: toggleSidebar } = useSidebarCollapsed();
  const [refreshTrigger, setRefreshTrigger] = useState(0);
  const [prevProfileLoading, setPrevProfileLoading] = useState(true);
  if (prevProfileLoading && !profileLoading) {
    setPrevProfileLoading(false);
    setCurrentLanguage(profile.preferredLanguage);
    setTtsEnabled(profile.ttsEnabled);
    setAILanguage(profile.preferredLanguage);
  }
  const [meditationStep, setMeditationStep] = useState(0);
  const [showScrollFab, setShowScrollFab] = useState(false);
  const [unreadCount, setUnreadCount] = useState(0);
  const [showGuidedMeditation, setShowGuidedMeditation] = useState(false);
  const [showQuickWisdomCard, setShowQuickWisdomCard] = useState(false);
  const [pipelineSteps, setPipelineSteps] = useState<PipelineStep[]>([]);
  const [showPipeline, setShowPipeline] = useState(false);
  // Heartbeat pulse for "Still processing..." status events
  const [pipelineHeartbeat, setPipelineHeartbeat] = useState(false);
  const [teachingPreview, setTeachingPreview] = useState<TeachingPreview[]>([]);
  // Instant pill shown immediately on submit, before backend status events arrive
  const [showInstantPill, setShowInstantPill] = useState(false);
  // E6.2: the just-sent user query, surfaced in the optimistic placeholder pill.
  const [pendingQuery, setPendingQuery] = useState<string>('');
  // Message queueing state (Claude/Manus style): Allows seekers to queue follow-up prompts while streaming
  const [queuedMessages, setQueuedMessages] = useState<QueuedMessage[]>([]);
  const queuedMessagesRef = useRef<QueuedMessage[]>([]);
  const lastSubmitRef = useRef<{ text: string; at: number } | null>(null);
  const isSubmittingRef = useRef(false);
  const messagesRef = useRef<Message[]>(messages);
  useEffect(() => {
    queuedMessagesRef.current = queuedMessages;
  }, [queuedMessages]);
  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  const { teaching: dailyTeaching } = useDailyTeaching();
  const [teachingBannerDismissed, setTeachingBannerDismissed] = useState(isTeachingBannerDismissed);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const innerContentRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  // Id of the last guru message already handled (spoken or skipped). Ids, not text: the same answer can repeat.
  const lastGuruMessageRef = useRef<string>('');
  const isNearBottomRef = useRef(true);
  const titleGenerationRef = useRef<Set<string>>(new Set());
  const handsFreeVoiceRef = useRef(false);
  const voiceAwaitingPlaybackRef = useRef(false);
  const voiceSubmitRef = useRef<(text: string) => void>(() => {});
  const voiceResponseResolverRef = useRef<((text: string) => void) | null>(null);
  const voiceStreamHandlersRef = useRef<VoiceStreamHandlers | null>(null);
  const isVoiceModeOpenRef = useRef(false);
  const composerDockRef = useRef<HTMLDivElement>(null);
  const [dockHeightPx, setDockHeightPx] = useState(0);
  const composerReservePx = useMemo(() => computeComposerReservePx(dockHeightPx), [dockHeightPx]);
  const scrollFabBottomPx = useMemo(() => computeScrollFabBottomPx(dockHeightPx), [dockHeightPx]);
  /** AbortController for the in-flight streaming request — Stop button calls .abort(). */
  const streamControllerRef = useRef<AbortController | null>(null);
  const streamBufferRef = useRef<FrameBatchedStreamBuffer | null>(null);
  const pendingRevealMessageIdRef = useRef<string | null>(null);
  const revealedMessageIdsRef = useRef<Set<string>>(new Set());
  const userScrolledUpRef = useRef(false);
  const lastScrollTopRef = useRef(0);
  const programmaticScrollRef = useRef(false);
  useEffect(() => () => {
    streamControllerRef.current?.abort();
    streamBufferRef.current?.cancel();
  }, []);
  useEffect(() => () => {
    if (isIncognito) setIncognitoMode(false);
  }, [isIncognito]);
  /** The current background job ID running on the backend. */
  const currentJobIdRef = useRef<string | null>(null);

  // ── Scroll tracking ──────────────────────────────────────────────
  const handleScroll = useCallback(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const nearBottom = isScrollerNearBottom(
      {
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
      },
      120,
    );
    if (!programmaticScrollRef.current && el.scrollTop < lastScrollTopRef.current - 4) {
      userScrolledUpRef.current = true;
    }
    lastScrollTopRef.current = el.scrollTop;
    isNearBottomRef.current = nearBottom;
    setShowScrollFab(!nearBottom);
    if (nearBottom) setUnreadCount(0);
  }, []);

  const scrollToBottom = useCallback((behavior: ScrollBehavior = 'smooth') => {
    isNearBottomRef.current = true;
    userScrolledUpRef.current = false;
    pendingRevealMessageIdRef.current = null;
    const container = scrollContainerRef.current;
    if (container) {
      programmaticScrollRef.current = true;
      if (behavior === 'smooth') {
        container.scrollTo({
          top: container.scrollHeight,
          behavior: 'smooth',
        });
      } else {
        container.scrollTop = container.scrollHeight;
      }
      lastScrollTopRef.current = container.scrollTop;
      requestAnimationFrame(() => {
        programmaticScrollRef.current = false;
      });
    }
    setShowScrollFab(false);
    setUnreadCount(0);
  }, []);

  // ── Passive overflow observer (no forced bottom chasing) ─────────
  useEffect(() => {
    const container = scrollContainerRef.current;
    const inner = innerContentRef.current;
    if (!container || !inner || typeof ResizeObserver === 'undefined') return;

    const observer = new ResizeObserver(() => {
      // Do not overwrite scrollTop as the answer grows beyond the viewport;
      // only track whether latest lines sit below the fold so the jump FAB stays accurate.
      const nearBottom = isScrollerNearBottom(
        {
          scrollTop: container.scrollTop,
          scrollHeight: container.scrollHeight,
          clientHeight: container.clientHeight,
        },
        120,
      );
      isNearBottomRef.current = nearBottom;
      setShowScrollFab(!nearBottom);
    });

    observer.observe(inner);
    return () => {
      observer.disconnect();
    };
  }, []);

  // Reveal the beginning of each newly arriving answer once, without chasing its tail.
  useEffect(() => {
    const targetId = pendingRevealMessageIdRef.current;
    if (!targetId || revealedMessageIdsRef.current.has(targetId) || userScrolledUpRef.current) {
      return;
    }
    const targetMsg = messages.find((m) => m.id === targetId);
    const hasRenderablePayload =
      targetId === streamingMessageId
        ? deferredStreamingContent.trim().length > 0
        : Boolean(
            targetMsg &&
              (targetMsg.content.trim().length > 0 ||
                targetMsg.error ||
                (targetMsg.citations?.length ?? 0) > 0 ||
                (targetMsg.teachingPreview?.length ?? 0) > 0),
          );
    if (!hasRenderablePayload) return;

    const rafId = requestAnimationFrame(() => {
      const container = scrollContainerRef.current;
      if (!container || userScrolledUpRef.current || revealedMessageIdsRef.current.has(targetId)) {
        return;
      }
      const targetEl = container.querySelector<HTMLElement>(`[data-message-id="${targetId}"]`);
      if (!targetEl) return;

      revealedMessageIdsRef.current.add(targetId);
      if (pendingRevealMessageIdRef.current === targetId) {
        pendingRevealMessageIdRef.current = null;
      }

      const viewport = container.getBoundingClientRect();
      const nextTop = computeRevealAnswerScrollTop(
        { top: viewport.top, height: viewport.height - dockHeightPx },
        targetEl.getBoundingClientRect(),
        container.scrollTop,
        Math.max(0, container.scrollHeight - container.clientHeight),
      );
      if (nextTop !== null) {
        programmaticScrollRef.current = true;
        container.scrollTop = nextTop;
        lastScrollTopRef.current = nextTop;
        requestAnimationFrame(() => {
          programmaticScrollRef.current = false;
        });
      }
    });

    return () => cancelAnimationFrame(rafId);
  }, [messages, streamingMessageId, deferredStreamingContent, dockHeightPx]);

  // ── Unified stop handler (Esc key, Stop button, onStop prop) ─────
  const handleStopGeneration = useCallback(() => {
    streamBufferRef.current?.cancel();
    streamControllerRef.current?.abort();
    isSubmittingRef.current = false;
    if (currentJobIdRef.current) {
      const { endpoint } = getAIConfig();
      const baseUrl = endpoint?.replace(/\/api\/chat\/?$/, '') || '';
      const jobId = currentJobIdRef.current;
      currentJobIdRef.current = null;
      import('@/lib/chat/auth').then(async ({ getAccessToken }) => {
        try {
          const token = await getAccessToken();
          await fetch(`${baseUrl}/api/jobs/${jobId}`, {
            method: 'DELETE',
            headers: {
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
          });
        } catch (err) {
          console.error('Failed to cancel job:', err);
        }
      });
    }
    if (inputRef.current) {
      inputRef.current.focus();
    }
  }, []);

  // ── Esc to stop generating ───────────────────────────────────────
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && streamControllerRef.current) {
        handleStopGeneration();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  // ── Telemetry failure → toast ────────────────────────────────────
  useEffect(() => telemetryEvents.subscribe((title, summary) => {
    toast({ title, description: summary, variant: 'default', duration: 5000 });
  }), [toast]);

  // ── Textarea auto-resize ─────────────────────────────────────────
  const handleInputChange = useCallback((e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setInputValue(e.target.value);
  }, []);

  const handlePaste = useCallback((e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const pastedText = e.clipboardData.getData('text');
    const currentText = e.currentTarget.value;
    const combinedLength = currentText.length + pastedText.length;
    if (pastedText && combinedLength > PASTE_ATTACHMENT_THRESHOLD) {
      e.preventDefault();
      void handleAddFile({
        name: `pasted-text-${attachedFiles.length + 1}.txt`,
        content: currentText ? `${currentText}\n\n${pastedText}` : pastedText,
      }).then((added) => {
        if (!added) return;
        setInputValue('');
        toast({
          title: t('chat.convertedToAttachment', 'Converted to Attachment'),
          description: t('chat.pasteConverted', 'Text paste exceeded 8,000 characters and was converted to a text file.'),
        });
      });
    }
  }, [attachedFiles.length, handleAddFile, toast]);

  // Auto-resize textarea when inputValue changes (handles typing, STT, and templates)
  useEffect(() => {
    const ta = inputRef.current;
    if (ta) {
      // Reset to auto so scrollHeight reflects true content height;
      // Tailwind min-h-9 (36px) on PromptInputTextarea keeps the visual floor.
      ta.style.height = 'auto';
      ta.style.height = `${Math.min(ta.scrollHeight, 320)}px`;
    }
  }, [inputValue]);

  // Sync profile changes into local chat state + push language to AI service
  useEffect(() => {
    setCurrentLanguage(profile.preferredLanguage);
    setTtsEnabled(profile.ttsEnabled);
    setAILanguage(profile.preferredLanguage);
  }, [profile.preferredLanguage, profile.ttsEnabled]);

  // Pre-seed chat composer if intent or q exists in query parameters
  useEffect(() => {
    const qParam = searchParams.get('q');
    const intent = searchParams.get('intent');
    let message = '';
    if (qParam) {
      message = qParam;
    } else if (intent) {
      if (intent === 'anxious') {
        message = t('chat.intentAnxious', 'I am feeling anxious and overwhelmed. Can you guide me to find calm?');
      } else if (intent === 'restless') {
        message = t('chat.intentRestless', 'My mind is restless and full of thoughts. How can I return to stillness?');
      } else if (intent === 'peace') {
        message = t('chat.intentPeace', 'I want to experience deeper inner peace. What teachings or practices do you suggest?');
      } else if (intent === 'gratitude') {
        message = t('chat.intentGratitude', 'I want to connect with gratitude and love today. How can I shift my state?');
      }
    }

    if (message) {
      setInputValue(message);
      const nextParams = new URLSearchParams(searchParams);
      nextParams.delete('q');
      nextParams.delete('intent');
      setSearchParams(nextParams, { replace: true });

      // Focus the composer
      setTimeout(() => {
        inputRef.current?.focus();
      }, 300);
    }
  }, [searchParams, setSearchParams]);

  // Text-to-Speech hook
  const { speak, stop: stopSpeaking, isSpeaking, isSupported: ttsSupported } = useTextToSpeech({
    lang: currentLanguage,
    rate: profile.ttsRate,
    speaker: profile.speaker || profile.preferredVoice || 'priya',
    onError: (err) => {
      toast({
        title: t('chat.voiceOutputNotice', 'Voice Output Notice'),
        description: err,
        variant: 'destructive',
        duration: 4000,
      });
    },
  });

  // Initialize or load conversation on mount
  useEffect(() => {
    if (profileLoading) return;
    let cancelled = false;
    (async () => {
      const currentId = await getCurrentConversationId(historyScope);
      let conversation: Conversation | null = null;

      if (currentId) {
        conversation = await loadConversation(currentId, historyScope);
      }

      if (!conversation) {
        const existingConversations = await loadConversations(historyScope);
        if (existingConversations.length > 0) {
          conversation = existingConversations[0];
        } else {
          conversation = createNewConversation();
        }
      }

      if (cancelled) return;
      setCurrentConversation(conversation);

      if (conversation.messages.length > 0) {
        setMessages(conversation.messages);
      } else {
      const welcomeMessage: Message = {
        id: generateId(),
        role: 'guru',
        content: buildPersonalisedWelcome(profile.prePracticeLog, selected?.slug, (() => {
          try {
            const sessions = loadMeditationSessions();
            const last = sessions.filter(s => s.completed).sort((a, b) =>
              (b.completedAt ?? b.startedAt).getTime() - (a.completedAt ?? a.startedAt).getTime()
            )[0];
            return last?.mood;
          } catch { return undefined; }
        })()),
        timestamp: new Date(),
        isWelcome: true,
      };
      setMessages([welcomeMessage]);
    }

    await setCurrentConversationId(conversation.id, historyScope);

    // ── Restore partial stream checkpoint ─────────────────────────────
    try {
      const raw = checkpointKey && sessionStorage.getItem(checkpointKey);
      if (raw) {
        const cp = JSON.parse(raw) as { conversationId: string; messageId: string; content: string; timestamp: number };
        const age = Date.now() - cp.timestamp;
        if (historyScope && isCurrentChatHistoryScope(historyScope)
          && age < 60_000 && cp.conversationId === conversation.id && cp.content.length > 20) {
          const restoredMsg: Message = {
            id: cp.messageId,
            role: 'guru',
            content: cp.content + t('chat.interruptedMarker', '\n\n*(Response was interrupted — tap Regenerate to try again)*'),
            timestamp: new Date(cp.timestamp),
          };
          setMessages(prev => {
            if (prev.some(m => m.id === cp.messageId)) return prev;
            return [...prev, restoredMsg];
          });
        }
        if (checkpointKey && historyScope && isCurrentChatHistoryScope(historyScope)) {
          sessionStorage.removeItem(checkpointKey);
        }
      }
    } catch { /* non-fatal */ }

    requestAnimationFrame(() => {
      const container = scrollContainerRef.current;
      if (!container) return;
      // Anchor-based resume: scroll to the last message's own DOM node rather
      // than jumping to scrollHeight. Robust to late-loading citations/images
      // still growing the container after this frame; falls back to the raw
      // height jump if no message nodes have rendered yet at all.
      const nodes = Array.from(container.querySelectorAll<HTMLElement>('[data-message-id]'));
      const anchorId = resolveResumeAnchor(
        nodes.map((n) => ({ id: n.dataset.messageId ?? '' })),
        null,
      );
      const target = anchorId ? nodes.find((n) => n.dataset.messageId === anchorId) : null;
      if (target) {
        target.scrollIntoView({ block: 'end' });
      } else {
        container.scrollTop = container.scrollHeight;
      }
    });
  })();
    return () => { cancelled = true; };
    // Run-once-per-mount (gated on profileLoading): `profile.prePracticeLog` and
    // `selected?.slug` only seed the welcome copy. Re-running on those would
    // reload the conversation and clobber live messages mid-session.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [profileLoading]);

  // Track whether the user has interacted with the page so autoplay policies allow audio.
  const hasUserInteractedRef = useRef(false);
  useEffect(() => {
    const markInteracted = () => {
      hasUserInteractedRef.current = true;
    };
    window.addEventListener('click', markInteracted, { once: true });
    window.addEventListener('keydown', markInteracted, { once: true });
    return () => {
      window.removeEventListener('click', markInteracted);
      window.removeEventListener('keydown', markInteracted);
    };
  }, []);

  const stripPlainText = useCallback((content: string): string => {
    return content
      .replace(/```[\s\S]*?```/g, ' ')
      .replace(/\[(\d+(?:\s*,\s*\d+)*)\]/g, ' ')
      .replace(/[#*_>`]/g, '')
      .replace(/\s+/g, ' ')
      .trim();
  }, []);

  // Auto-speak ONLY for newly generated guru messages — never on initial mount
  // or when switching conversations (avoids unwanted speaker when entering /chat).

  const ttsInitializedRef = useRef(false);
  useEffect(() => {
    // Voice mode waits on this effect for the answer, so it must run even when read-aloud is off.
    const voiceModeWaiting = voiceResponseResolverRef.current !== null;
    if ((!ttsEnabled && !voiceModeWaiting) || messages.length === 0) {
      // Seed the ref so the next message change is treated as "new"
      if (messages.length > 0) {
        lastGuruMessageRef.current = messages[messages.length - 1]?.id ?? '';
      }
      ttsInitializedRef.current = true;
      return;
    }

    // Skip first run: don't speak the already-existing last message on mount/switch
    // Voice mode is explicitly waiting for this answer, so never treat it as the already-seen one.
    if (!ttsInitializedRef.current && !voiceModeWaiting) {
      ttsInitializedRef.current = true;
      lastGuruMessageRef.current = messages[messages.length - 1]?.id ?? '';
      return;
    }

    const lastMessage = messages[messages.length - 1];
    const speakable = speakableMessageText(lastMessage);
    if (
      lastMessage.role === 'guru' &&
      speakable &&
      !isStreaming &&
      lastMessage.id !== lastGuruMessageRef.current
    ) {
      lastGuruMessageRef.current = lastMessage.id;
      // If interactive voice mode is waiting for response, resolve it
      if (voiceResponseResolverRef.current) {
        const cleanWisdom = stripPlainText(speakable);
        const resolver = voiceResponseResolverRef.current;
        voiceResponseResolverRef.current = null;
        resolver(cleanWisdom);
      } else if ((profile.voiceAutoplay || handsFreeVoiceRef.current) && hasUserInteractedRef.current && !isVoiceModeOpenRef.current) {
        // Regular autoplay is explicitly opt-in. Hands-free voice is a temporary
        // session mode, so it may speak each completed answer without changing the
        // saved profile preference.
        if (handsFreeVoiceRef.current) voiceAwaitingPlaybackRef.current = true;
        speak(stripPlainText(speakable), lastMessage.language);
      }
    } else if (voiceResponseResolverRef.current && !isStreaming && lastMessage?.error) {
      const resolver = voiceResponseResolverRef.current;
      voiceResponseResolverRef.current = null;
      resolver(t('voice.errorMessage', 'Unable to receive teaching right now. Please try again.'));
    } else if (voiceResponseResolverRef.current && !isStreaming && lastMessage?.role === 'guru' && !speakable) {
      const resolver = voiceResponseResolverRef.current;
      voiceResponseResolverRef.current = null;
      resolver('');
    }
  }, [messages, ttsEnabled, speak, isStreaming, profile.voiceAutoplay, stripPlainText, t]);

  // Reset TTS gate when switching conversations
  useEffect(() => {
    ttsInitializedRef.current = false;
  }, [currentConversation?.id]);

  // Voice recognition hook
  const {
    transcript,
    interimTranscript,
    isListening,
    isTranscribing = false,
    isSupported: voiceSupported,
    transportMode: voiceTransportMode,
    error: voiceError,
    clearError: clearVoiceError,
    startListening,
    stopListening,
    resetTranscript,
  } = useSpeechRecognition({
    lang: currentLanguage,
    useSarvam: currentLanguage !== 'en',
    onTranscript: (text, isFinal) => {
      if (isFinal) {
        const finalText = text.trim();
        resetTranscript();
        if (!finalText) return;
        if (handsFreeVoiceRef.current) {
          setInputValue('');
          voiceSubmitRef.current(finalText);
        } else {
          setInputValue(prev => prev + text + ' ');
        }
      }
    },
    onError: (error) => {
      toast({
        title: t('chat.voiceError', 'Voice Error'),
        description: error,
        variant: 'destructive',
      });
      setVoiceEnabled(false);
    },
    onLanguageDetected: (detectedLang) => {
      const detectedLangObj = LANGUAGES.find(
        (l) => l.bcp47.toLowerCase() === detectedLang.toLowerCase() || l.code.toLowerCase() === detectedLang.toLowerCase()
      );
      if (!detectedLangObj || detectedLangObj.code === currentLanguage) return;
      // Don't re-prompt for the same language in the same session
      const dismissKey = `lang_dismiss_${detectedLangObj.code}`;
      if (sessionStorage.getItem(dismissKey)) return;

      toast({
        title: t('chat.detectedLang', { name: detectedLangObj.name }),
        description: t('chat.switchLang', { native: detectedLangObj.native }),
        duration: 8000,
        action: (
          <ToastAction
            altText={t('chat.switchLang', { native: detectedLangObj.native })}
            onClick={() => handleLanguageChange(detectedLangObj.code)}
          >
            {t('chat.switchLangButton', 'Switch')}
          </ToastAction>
        ),
      });
      // Mark this detection as seen for the session if user ignores it
      sessionStorage.setItem(dismissKey, '1');
    },
  });

  useEffect(() => {
    setVoiceEnabled(isListening || Boolean(isTranscribing));
  }, [isListening, isTranscribing]);

  // Handle dictation microphone toggle.
  const handleVoiceToggle = useCallback(() => {
    if (!voiceSupported) {
      toast({
        title: t('chat.voiceNotSupported'),
        description: t('chat.voiceNotSupportedDesc'),
        variant: 'destructive',
      });
      return;
    }

    if (isHandsFreeVoice) {
      handsFreeVoiceRef.current = false;
      voiceAwaitingPlaybackRef.current = false;
      setIsHandsFreeVoice(false);
      stopListening();
      stopSpeaking();
      setVoiceEnabled(false);
      return;
    }

    if (isListening || isTranscribing || voiceEnabled) {
      stopListening();
      setVoiceEnabled(false);
    } else {
      unlockAudioPlayback();
      startListening();
      setVoiceEnabled(true);
    }
  }, [voiceEnabled, isListening, isTranscribing, voiceSupported, isHandsFreeVoice, startListening, stopListening, stopSpeaking, toast]);

  const handleHandsFreeVoiceToggle = useCallback(() => {
    if (!voiceSupported || !ttsSupported) {
      toast({
        title: t('chat.voiceConversationUnavailable', 'Voice conversation unavailable'),
        description: t('chat.voiceConversationUnavailableDesc', 'This browser needs microphone access and voice output support for hands-free conversation.'),
        variant: 'destructive',
      });
      return;
    }

    if (handsFreeVoiceRef.current) {
      handsFreeVoiceRef.current = false;
      voiceAwaitingPlaybackRef.current = false;
      setIsHandsFreeVoice(false);
      stopListening();
      stopSpeaking();
      setVoiceEnabled(false);
      return;
    }

    unlockAudioPlayback();
    handsFreeVoiceRef.current = true;
    setIsHandsFreeVoice(true);
    setTtsEnabled(true);
    setVoiceEnabled(true);
    hasUserInteractedRef.current = true;
    startListening();
  }, [voiceSupported, ttsSupported, startListening, stopListening, stopSpeaking, toast]);

  useEffect(() => {
    if (!isHandsFreeVoice) {
      voiceAwaitingPlaybackRef.current = false;
      return;
    }
    if (!isSpeaking && voiceAwaitingPlaybackRef.current) {
      voiceAwaitingPlaybackRef.current = false;
      startListening();
      setVoiceEnabled(true);
    }
  }, [isHandsFreeVoice, isSpeaking, startListening]);

  // Handle TTS toggle
  const handleTtsToggle = useCallback(() => {
    if (!ttsSupported) {
      toast({
        title: t('chat.ttsNotSupported'),
        description: t('chat.ttsNotSupportedDesc'),
        variant: 'destructive',
      });
      return;
    }

    if (ttsEnabled) {
      stopSpeaking();
      if (handsFreeVoiceRef.current) {
        handsFreeVoiceRef.current = false;
        voiceAwaitingPlaybackRef.current = false;
        setIsHandsFreeVoice(false);
        stopListening();
        setVoiceEnabled(false);
      }
      setTtsEnabled(false);
      toast({
        title: `🔇 ${t('chat.voiceOutputDisabled')}`,
        description: t('chat.voiceOutputDisabledDesc', 'Answers will no longer be read aloud.'),
        duration: 2000,
      });
    } else {
      unlockAudioPlayback();
      setTtsEnabled(true);
      toast({
        title: `🔊 ${t('chat.voiceOutputEnabled')}`,
        description: t('chat.voiceOutputEnabledDesc', 'Answers will be read aloud.'),
        duration: 2000,
      });
    }
  }, [ttsEnabled, ttsSupported, stopSpeaking, stopListening, toast]);

  // Handle language change — persist to profile, push to AI service, restart STT in new lang
  const handleLanguageChange = useCallback((code: string) => {
    setCurrentLanguage(code);
    setAILanguage(code);
    clearResponseCache();
    updateProfile({ preferredLanguage: code });

    // The chat selector controls both the language sent to the Guru and the
    // language of the surrounding product UI. Previously only the AI/STT
    // language changed, leaving buttons, profile labels and chat chrome in the
    // previous language — making the selector appear broken to users.
    void changeUiLanguage(code).catch(() => {
      toast({
        title: t('common.error', 'Could not switch language'),
        description: t('chat.languageSwitchFailed', 'The conversation language was updated, but some interface text could not be translated.'),
        variant: 'destructive',
      });
    });

    const newLangObj = LANGUAGES.find((l) => l.code === code);
    toast({
      title: `🌐 ${t('chat.languageSwitched')}`,
      description: t('chat.languageSetTo', { name: newLangObj?.native || newLangObj?.name || code }),
      duration: 3000,
    });

    if (isListening) {
      stopListening();
      setTimeout(() => startListening(), 150);
    }
  }, [isListening, stopListening, startListening, updateProfile, toast, t]);

  // Save conversation whenever messages change (use ref to avoid re-render loop)
  const currentConversationRef = useRef(currentConversation);
  currentConversationRef.current = currentConversation;

  const lastSavePromiseRef = useRef<Promise<void>>(Promise.resolve());
  const latestSaveIdRef = useRef<number>(0);
  const isSavingRef = useRef<boolean>(false);

  useEffect(() => {
    if (isIncognito) return;
    const conv = currentConversationRef.current;
    if (conv && messages.length > 0) {
      const updatedConversation: Conversation = {
        ...conv,
        messages,
        messageCount: messages.length,
        preview: conv.preview && conv.preview !== 'New conversation'
          ? conv.preview
          : getConversationPreview(messages),
        updatedAt: new Date(),
        summary: conv.summary,
      };

      const mySaveId = ++latestSaveIdRef.current;

      const performSave = async () => {
        isSavingRef.current = true;
        try {
          await saveConversation(updatedConversation, true, historyScope);
          if (historyScope && isCurrentChatHistoryScope(historyScope) && mySaveId === latestSaveIdRef.current) {
            setCurrentConversation(updatedConversation);
            setRefreshTrigger(prev => prev + 1);
          }
           // DB trigger `touch_user_last_message` handles profile columns on chat message insert.
          if (historyScope && isCurrentChatHistoryScope(historyScope)) {
            try { localStorage.setItem(scopedChatKey(historyScope, 'askmukthiguru_last_seen'), Date.now().toString()); } catch { /* storage may be unavailable (private browsing, quota, disabled) -- best-effort */ }
          }
        } finally {
          if (mySaveId === latestSaveIdRef.current) {
            isSavingRef.current = false;
          }
        }
      };

      if (!isSavingRef.current) {
        lastSavePromiseRef.current = performSave();
      } else {
        lastSavePromiseRef.current = lastSavePromiseRef.current
          .catch(() => {})
          .then(performSave);
      }
    }
  }, [messages, isIncognito, historyScope]);

  // Track unread messages when we are not near the bottom
  useEffect(() => {
    if (!isNearBottomRef.current && messages.length > 0 && messages[messages.length - 1].role === 'guru') {
      setUnreadCount(prev => prev + 1);
    }
  }, [messages]);

  type SubmitOptions = {
    appendUser?: boolean;
    baseMessages?: Message[];
    historyMessages?: Message[];
    bypassCache?: boolean;
    forceImmediate?: boolean;
    languageOverride?: string;
    attachmentOverride?: { name: string; content: string }[];
    /** Explicit "personalize this teaching" request (T-B14); identifies the served clip. */
    personalizeTeaching?: PersonalizeTeachingRef;
  };
  type SubmitEvent = React.FormEvent | React.KeyboardEvent<HTMLTextAreaElement> | React.MouseEvent;

  const submitImpl = async (
    e?: SubmitEvent,
    overrideText?: string,
    options: SubmitOptions = {},
  ) => {
    const resolveVoiceTurn = (text = '') => {
      if (voiceResponseResolverRef.current) {
        const resolver = voiceResponseResolverRef.current;
        voiceResponseResolverRef.current = null;
        resolver(text);
      }
      voiceStreamHandlersRef.current = null;
    };

    if (e && 'preventDefault' in e) {
      e.preventDefault();
    }
    if (!historyScope || !isCurrentChatHistoryScope(historyScope)) {
      resolveVoiceTurn('');
      return;
    }
    const textToSend = (overrideText !== undefined && overrideText !== '') ? overrideText : inputValue;
    const turnLanguage = options.languageOverride ?? currentLanguage;
    const decision = decideSubmit({
      text: textToSend,
      active: isTyping || isStreaming,
      forceImmediate: !!options.forceImmediate,
      contextExhausted: conversationContextExhausted,
      quotaExceeded,
    });
    if (decision === 'empty') {
      resolveVoiceTurn('');
      return;
    }

    // Refuse a send that cannot start BEFORE touching the active answer: the
    // context-full and quota gates used to run after the abort below, so a
    // refused send still killed the answer the seeker was reading.
    // A context-exhausted conversation is intentionally read-only until the seeker continues in a new chat.
    if (decision === 'blocked_context') {
      toast({ title: t('chat.contextFull', 'Conversation context is full'), description: t('chat.contextFullHint', 'Start a new conversation to continue.') });
      resolveVoiceTurn('');
      return;
    }

    // Anonymous quota gate: once the backend has refused a message, don't keep
    // sending (avoids wasting quota retries and gives a stable UI state).
    if (decision === 'blocked_quota') {
      toast({ title: t('chat.messageLimitReached', 'Message limit reached'), description: t('chat.messageLimitHint', 'Your free messages are used up for now. Please try again later.') });
      resolveVoiceTurn('');
      return;
    }

    // Message queueing (Claude / Manus style): If currently generating and not forced immediate, enqueue!
    if (decision === 'queue') {
      const newQueued: QueuedMessage = {
        id: generateId(),
        text: textToSend.trim(),
        language: currentLanguage,
        attachedFiles: attachedFiles.map((f) => ({ name: f.name, content: f.content })),
        timestamp: Date.now(),
      };
      queuedMessagesRef.current = [...queuedMessagesRef.current, newQueued];
      setQueuedMessages((prev) => [...prev, newQueued]);
      setInputValue('');
      setAttachedFiles([]);
      hapticAudio.playTapTick();
      resolveVoiceTurn('');
      return;
    }

    if (isSubmittingRef.current && !options.forceImmediate) {
      resolveVoiceTurn('');
      return;
    }

    // Rapid repeated sends (double tap, key repeat, Enter + button) reach here
    // before React re-renders the cleared composer; drop the identical repeat.
    if (overrideText === undefined) {
      if (isDuplicateSubmit(lastSubmitRef.current, textToSend, Date.now())) {
        resolveVoiceTurn('');
        return;
      }
      lastSubmitRef.current = { text: textToSend, at: Date.now() };
    }

    setInputValue('');
    setAttachedFiles([]);
    isSubmittingRef.current = true;

    // If forced immediate or new turn: if active, abort previous request before starting new one
    if (decision === 'interrupt') {
      streamControllerRef.current?.abort();
      if (currentJobIdRef.current) {
        fetch(`${BACKEND_URL}/api/jobs/${currentJobIdRef.current}`, { method: 'DELETE' }).catch(() => {});
      }
      setIsTyping(false);
      setIsStreaming(false);
      setShowPipeline(false);
      setPipelineSteps([]);
      setShowInstantPill(false);
      streamControllerRef.current = null;
      currentJobIdRef.current = null;
    }

    // Show instant pill immediately on submit — appears before any backend status events
    setShowInstantPill(true);
    setPendingQuery(textToSend.trim());
    setTeachingPreview([]);

    const appendUser = options.appendUser ?? true;
    const baseMessages = options.baseMessages ?? messages;
    const historyMessages = options.historyMessages ?? baseMessages;
    const isFirstUserMessage = appendUser && baseMessages.every((m) => m.role !== 'user');

    // Append user's message and clear the input IMMEDIATELY so the UI feels
    // responsive. Translation (if needed) runs after — it only affects the
    // text sent to the AI, not what the user sees in their own bubble.
    const userMessage: Message = {
      id: generateId(),
      role: 'user',
      content: textToSend.trim(), // always show original language in chat bubble
      timestamp: new Date(),
      language: turnLanguage,
      // T-B14: persist the personalize ref on the user bubble so a later
      // regenerate/edit of this message resends with the same clip identity.
      ...(options.personalizeTeaching ? { personalizeTeaching: options.personalizeTeaching } : {}),
    };

    if (appendUser) {
      setMessages((prev) => {
        const next = [...prev, userMessage];
        messagesRef.current = next;
        return next;
      });
    } else if (options.baseMessages) {
      setMessages(options.baseMessages);
      messagesRef.current = options.baseMessages;
    }
    if (!overrideText) {
      setInputValue('');
      setAttachedFiles([]);
    }

    // Translate non-English input → English for the AI. User already sees
    // their original text; this only affects what we forward downstream.
    // NOTE (H2.7): this runs AFTER the user message is appended and the input
    // is cleared (lines above), so it cannot block user message rendering or
    // input clearing. Instrumented below to confirm that contract holds.
    // PERSONALIZE skip: the prompt is an internal English-only directive; translating
    // it corrupts the backend's clip-lookup key (T-B14).
    let textForAI = textToSend.trim();
    if (translateActive && turnLanguage === currentLanguage && !options.personalizeTeaching) {
      const translateT0 = performance.now();
      try {
        textForAI = await translateToEnglish(textToSend.trim());
        const translateMs = Math.round(performance.now() - translateT0);
        console.info('[Translation] translateToEnglish', {
          ms: translateMs,
          blockedRender: false,
          inputLen: textToSend.trim().length,
          outputLen: textForAI.length,
        });
      } catch {
        const translateMs = Math.round(performance.now() - translateT0);
        console.warn('[Translation] translateToEnglish failed (fail-safe used)', {
          ms: translateMs,
          blockedRender: false,
        });
        // fail-safe: continue with original text
      }
    }

    if (!isCurrentChatHistoryScope(historyScope)) {
      resolveVoiceTurn('');
      return;
    }

    // Keep uploaded material separate from the user question. The backend treats
    // it as bounded, untrusted evidence instead of mixing it into personal memory.
    // An explicit (even empty) override wins: a drained queued turn must never
    // pick up files the seeker attached to a later draft.
    const filesForTurn = resolveTurnFiles(options.attachmentOverride, attachedFiles);
    const attachmentContext = filesForTurn.length > 0
      ? filesForTurn
        .map(f => `[Attached File: ${f.name}]\n${f.content}`)
        .join('\n\n')
        .slice(0, 8000)
      : undefined;

    // The AI-bound text may differ (translated)
    const aiText = textForAI;

    // Reset textarea height and refocus
    if (inputRef.current) {
      inputRef.current.style.height = '';
      inputRef.current.focus();
    }

    // Reveal submitted turn cleanly; subsequent answer growth stays reader-controlled.
    isNearBottomRef.current = true;
    userScrolledUpRef.current = false;
    setIsTyping(true);

    // Convert messages to API format
    const messageHistory: MessagePayload[] = historyMessages.map((m) => ({
      role: m.role === 'guru' ? 'assistant' : 'user',
      content: m.content,
    }));

    // Check cache first — use aiText (translated) as the cache key so identical
    // questions in different scripts deduplicate properly.
    const cacheInput = attachmentContext ? `${aiText}\n${attachmentContext}` : aiText;
    const allMsgs = [...messageHistory, { role: 'user' as const, content: cacheInput }];
    const cacheKey = `${historyScope.generation}:${turnLanguage}:${hashMessages(allMsgs)}`;

    const drainNextQueuedMessage = () => {
      const nextMsg = queuedMessagesRef.current[0];
      if (!nextMsg) return;
      queuedMessagesRef.current = queuedMessagesRef.current.slice(1);
      setQueuedMessages((prev) => prev.slice(1));
      setTimeout(() => {
        submitImplRef.current(undefined, nextMsg.text, {
          forceImmediate: true,
          languageOverride: nextMsg.language,
          attachmentOverride: nextMsg.attachedFiles,
          baseMessages: messagesRef.current,
        });
      }, 250);
    };

    const isTempChat = isIncognito || currentConversation?.isTemporary;
    const cached = (options.bypassCache || isTempChat) ? null : getCachedResponse(cacheKey);

    // The backend owns durable history/personalization. The client still sends a
    // bounded fallback history for new/racy conversations where the server-side
    // row has not committed yet.
    const requestHistory = isIncognito ? [] : messageHistory.slice(-50);
    const requestSummary = isIncognito ? undefined : currentConversation?.summary;
    const requestSessionId = isIncognito ? undefined : currentConversation?.id;

    if (cached) {
      const guruMessage: Message = {
        id: generateId(),
        role: 'guru',
        content: cached.content,
        timestamp: new Date(),
        citations: cached.citations,
        teachingPreview: teachingPreviewsFromCitations(cached.citations),
      };
      lastGuruMessageRef.current = guruMessage.id;
      pendingRevealMessageIdRef.current = guruMessage.id;
      userScrolledUpRef.current = false;
      setMessages((prev) => {
        const next = [...prev, guruMessage];
        messagesRef.current = next;
        return next;
      });
      setIsTyping(false);
      setShowInstantPill(false);
      isSubmittingRef.current = false;
      resolveVoiceTurn(stripPlainText(speakableMessageText(guruMessage)));
      // Cached completions are real completions too: continue draining the
      // queue so a cached first queued turn cannot strand the remaining turns.
      drainNextQueuedMessage();
      return;
    }

    if (
      isFirstUserMessage &&
      currentConversation?.id &&
      !isIncognito &&
      !currentConversation.isTemporary &&
      !titleGenerationRef.current.has(currentConversation.id)
    ) {
      titleGenerationRef.current.add(currentConversation.id);
      // Title generation uses the original user text (their language), which is more natural
      generateConversationTitle(userMessage.content, { historyScope }).then(async (title) => {
        if (isCurrentChatHistoryScope(historyScope) && currentConversationRef.current?.id === currentConversation.id && !currentConversationRef.current?.isTemporary) {
          const updated = { ...currentConversationRef.current, preview: title, updatedAt: new Date() };
          setCurrentConversation(updated);
          await saveConversation(updated, true, historyScope);
        }
        setRefreshTrigger((prev) => prev + 1);
      }).catch(() => {
        titleGenerationRef.current.delete(currentConversation.id);
      });
    }

    // Memory/personalization is assembled server-side in one bounded context
    // pipeline. Keeping the browser out of the memory lookup avoids a duplicate
    // embedding/retrieval pass and gives the server a single privacy boundary.
    const seekerContext = undefined;

    // Try streaming first (skip when awaiting Serene Mind to avoid leaking blocked content during stream)
    const streamingGuruId = generateId();
    let streamingWorked = false;
    let contextExhaustedThisTurn = false;
    let streamAbortedByUser = false;
    let fullContent = '';
    let finalIntent = 'CASUAL';
    let checkpointInterval: ReturnType<typeof setInterval> | undefined;
    let jsonCompletedSuccessfully = false;
    let streamCompleted = false;
    let streamedBlocked = false;
    // Hoisted beside fullContent: the catch block below reads this when the
    // stream dies, so it must live at try/catch scope, not in the nested
    // streaming-prep block (a `let` there is invisible to catch → TDZ error).
    let streamedFinalText: string | null = null;
    let gotFirstToken = false;
    let removeScopeAbortListener: (() => void) | undefined;


    if (!isAwaitingSereneMind) {
      try {
        const lastSereneMindAt = isIncognito ? undefined : getLastCompletedMeditationTimestamp();

        // Fresh AbortController for this turn — Stop button calls .abort().
        const controller = new AbortController();
        streamControllerRef.current = controller;
        const abortForScopeChange = () => controller.abort();
        historyScope.signal.addEventListener('abort', abortForScopeChange, { once: true });
        removeScopeAbortListener = () => historyScope.signal.removeEventListener('abort', abortForScopeChange);

        const stream = sendMessageStreaming(
          requestHistory,
          aiText,  // translated (English) text sent to AI
          meditationStep,
          requestSummary,
          requestSessionId,
          lastSereneMindAt,
          seekerContext || undefined,
          isIncognito,
          controller.signal,
          undefined,
          undefined,
          responsePreferences,
          attachmentContext,
          turnLanguage,
          options.personalizeTeaching,
          undefined,
          historyScope,
        );

        // Show pipeline thinking pills — start with Safety check active immediately to eliminate blank gap
        setPipelineSteps([
          { id: 'step-1', label: t('chat.safetyCheck', 'Safety check'), status: 'active' as const, step: 1, totalSteps: 8, node: 'input_guardrail' }
        ]);
        setShowPipeline(true);

        // Add an empty guru message that we'll fill progressively
        const emptyGuru: Message = {
          id: streamingGuruId,
          role: 'guru',
          content: '',
          language: turnLanguage,
          timestamp: new Date(),
        };
        pendingRevealMessageIdRef.current = streamingGuruId;
        userScrolledUpRef.current = false;
        setMessages((prev) => [...prev, emptyGuru]);
        setIsStreaming(true);
        setStreamingMessageId(streamingGuruId);
        setIsTyping(false);

        // ── 500ms stream persistence checkpoint ────────────────────────
        // Skipped entirely in incognito — writing live answer text to
        // sessionStorage would leak "confidential" content the incognito
        // banner explicitly promises not to save.
        checkpointInterval = setInterval(() => {
          if (checkpointKey && historyScope && isCurrentChatHistoryScope(historyScope)
            && !isIncognito && !currentConversation?.isTemporary && fullContent.length > 20) {
            try {
              sessionStorage.setItem(checkpointKey, JSON.stringify({
                conversationId: currentConversation?.id ?? '',
                messageId: streamingGuruId,
                content: fullContent,
                timestamp: Date.now(),
              }));
            } catch { /* storage full — ignore */ }
          }
        }, 500);
        // ────────────────────────────────────────────────────────────────

        gotFirstToken = false;
        streamCompleted = false;
        streamedFinalText = null;
        let streamedCitations: Citation[] = [];
        let streamedMedStep = 0;
        streamedBlocked = false;
        let streamedBlockReason: string | null = null;
        let streamedProactiveSereneMind: ProactiveSereneMindTrigger | null = null;
        let streamedFollowUpSuggestions: string[] = [];
        let streamedConfidenceScore: number | null = null;
        let streamedConfidenceReason: string | null = null;
        let streamedLiveLogisticsEvents: LiveLogisticsEvent[] = [];
        let streamedTeachingPreview: TeachingPreview[] = [];
        let streamedGuidancePlan: GuidancePlan | null = null;
        let streamedAnswerEvidence: AnswerEvidence | null = null;
        let streamedPersonalizationProvenance: import('@/lib/chat/types').PersonalizationProvenance | null = null;
        let streamedGroundingState: GroundingState = 'abstained';
        let streamedFaithfulnessScore: number | null = null;
        let streamedRelevancyScore: number | null = null;
        let streamedHallucinationFlag: boolean | null = null;
        let streamedVerification: BackendMetadata | null = null;
        let streamedCitationsVerified: boolean | null = null;
        let streamedOrphanCitationsStripped: boolean | null = null;
        let streamedReleaseManifest: BackendMetadata | null = null;
        let streamedProvenanceManifest: BackendMetadata | null = null;
        let streamedAiProvenance: BackendMetadata | null = null;
        let streamedTraceId: string | null = null;
        let streamedLatencyMs: number | null = null;
        let streamedModelUsed: string | null = null;
        let streamedModelProvider: string | null = null;
        let streamedQueryTier: string | null = null;
        let streamedIsFirstPersonAbstain: boolean | null = null;
        let streamedRouteDecision: string | null = null;
        let streamedSafetyNotices: string[] = [];
        let streamedRelatedClips: Citation[] = [];
        let streamedEpistemicCategory: string | null = null;
        let streamedComprehensionRecovery: Message['comprehensionRecovery'] = null;

        const streamBuffer = new FrameBatchedStreamBuffer({
          onFlush: (text: string) => {
            startTransition(() => {
              setStreamingContent(text);
            });
          },
        });
        streamBufferRef.current = streamBuffer;

        const voiceSentenceAccumulator = voiceStreamHandlersRef.current
          ? new SentenceAccumulator(15)
          : null;

        for await (const chunk of stream) {
          if (chunk.type === 'stage') {
            setShowInstantPill(false);
            setPendingQuery('');
            const label = mapNodeToLabel(chunk.node);
            setPipelineSteps((prev) => {
              // De-duplicate if last step has the same label or node
              if (
                prev.length > 0 &&
                (prev[prev.length - 1].label === label || prev[prev.length - 1].node === chunk.node)
              ) {
                return prev.map((s, idx) =>
                  idx === prev.length - 1
                    ? {
                        ...s,
                        status: 'active' as const,
                        step: chunk.step,
                        totalSteps: chunk.total_steps,
                        node: chunk.node,
                        label,
                      }
                    : s
                );
              }
              // Mark all previous steps as done
              const updated = prev.map((s) =>
                s.status === 'active' ? { ...s, status: 'done' as const } : s
              );
              return [
                ...updated,
                {
                  id: `step-${chunk.step}`,
                  label,
                  status: 'active' as const,
                  step: chunk.step,
                  totalSteps: chunk.total_steps,
                  node: chunk.node,
                },
              ];
            });
            continue;
          }

          if (chunk.type === 'teaching_preview') {
            streamedTeachingPreview = chunk.items;
            setTeachingPreview(chunk.items);
            setMessages((prev) =>
              prev.map((message) =>
                message.id === streamingGuruId
                  ? { ...message, teachingPreview: chunk.items }
                  : message,
              ),
            );
            continue;
          }

          if (chunk.type === 'status') {
            if (chunk.jobId) {
              currentJobIdRef.current = chunk.jobId;
            }
            // First status event from backend → hide instant pill
            setShowInstantPill(false);
            setPendingQuery('');
            // Pipeline status update → add or advance pills
            const label = mapStatusToLabel(chunk.text);
            // Handle heartbeat: pulse the current active step instead of adding a new step
            if (label === 'heartbeat') {
              setPipelineHeartbeat(true);
              continue;
            }
            setPipelineSteps((prev) => {
              // De-duplicate: if the latest step already has this label, just keep it active
              if (prev.length > 0 && prev[prev.length - 1].label === label) {
                return prev.map((s, idx) =>
                  idx === prev.length - 1 ? { ...s, status: 'active' as const } : s
                );
              }
              // Mark all previous steps as done
              const updated = prev.map((s) =>
                s.status === 'active' ? { ...s, status: 'done' as const } : s
              );
              // Add new active step
              return [...updated, { id: `step-${updated.length}`, label, status: 'active' as const }];
            });
            continue;
          }

          if (chunk.type === 'done') {
            streamCompleted = true;
            // Final metadata from backend — citations, intent, meditationStep, proactiveSereneMind, confidenceScore
            streamedCitations = chunk.citations;
            finalIntent = chunk.intent;
            streamedMedStep = chunk.meditationStep;
            streamedBlocked = chunk.blocked ?? false;
            streamedBlockReason = chunk.blockReason ?? null;
            streamedProactiveSereneMind = chunk.proactiveSereneMind ?? null;
            streamedFollowUpSuggestions = chunk.followUpSuggestions ?? [];
            streamedConfidenceScore = chunk.confidenceScore ?? null;
            streamedConfidenceReason = chunk.confidenceReason ?? null;
            streamedLiveLogisticsEvents = chunk.liveLogisticsEvents ?? [];
            streamedGuidancePlan = chunk.guidancePlan ?? null;
            streamedAnswerEvidence = chunk.answerEvidence ?? null;
            streamedPersonalizationProvenance = chunk.personalizationProvenance ?? null;
            streamedGroundingState = chunk.groundingState ?? (streamedBlocked ? 'safety_redirect' : 'abstained');
            streamedFaithfulnessScore = chunk.faithfulnessScore ?? null;
            streamedRelevancyScore = chunk.relevancyScore ?? null;
            streamedHallucinationFlag = chunk.hallucinationFlag ?? null;
            streamedVerification = chunk.verification ?? null;
            streamedCitationsVerified = chunk.citationsVerified ?? null;
            streamedOrphanCitationsStripped = chunk.orphanCitationsStripped ?? null;
            streamedReleaseManifest = chunk.releaseManifest ?? null;
            streamedProvenanceManifest = chunk.provenanceManifest ?? null;
            streamedAiProvenance = chunk.aiProvenance ?? null;
            streamedTraceId = chunk.traceId ?? null;
            streamedLatencyMs = chunk.latencyMs ?? null;
            streamedModelUsed = chunk.modelUsed ?? null;
            streamedModelProvider = chunk.modelProvider ?? null;
            streamedQueryTier = chunk.queryTier ?? null;
            streamedIsFirstPersonAbstain = chunk.isFirstPersonAbstain ?? null;
            streamedRouteDecision = chunk.routeDecision ?? null;
            streamedSafetyNotices = chunk.safetyNotices ?? [];
            streamedRelatedClips = chunk.relatedClips ?? [];
            streamedEpistemicCategory = chunk.epistemicCategory ?? null;
            streamedComprehensionRecovery = chunk.comprehensionRecovery ?? null;
            continue;
          }

          if (chunk.type === 'error') {
            const msgError = buildMessageError(chunk.errorCode, chunk.text);
            if (msgError.kind === 'context_exhausted') {
              contextExhaustedThisTurn = true;
              setConversationContextExhausted(true);
              setInputValue(textToSend.trim());
            }
            throw Object.assign(new Error(chunk.text), { errorCode: chunk.errorCode });
          }

          if (chunk.type === 'final') {
            streamedFinalText = chunk.text;
            continue;
          }

          // First token → hide pipeline pills
          if (!gotFirstToken) {
            gotFirstToken = true;
            // Mark all steps as done, then fade out
            setPipelineSteps((prev) => prev.map((s) => ({ ...s, status: 'done' as const })));
            setTimeout(() => setShowPipeline(false), 600);
            // Stop heartbeat pulse when actual content starts streaming
            setPipelineHeartbeat(false);
          }

          // Update the streaming message state in frame-batched chunks (no synthetic pace)
          fullContent += chunk.text;
          streamBuffer.push(chunk.text);

          if (voiceSentenceAccumulator && voiceStreamHandlersRef.current) {
            const newSentences = voiceSentenceAccumulator.push(chunk.text);
            for (const sentence of newSentences) {
              void voiceStreamHandlersRef.current.onSentence(sentence, false);
            }
          }
        }

        const authoritativeText = streamedFinalText !== null ? streamedFinalText : fullContent;
        fullContent = authoritativeText;
        streamBuffer.cancel();
        setStreamingContent(authoritativeText);

        if (voiceSentenceAccumulator && voiceStreamHandlersRef.current) {
          const flushed = voiceSentenceAccumulator.flush();
          for (let i = 0; i < flushed.length; i++) {
            const isLast = i === flushed.length - 1;
            void voiceStreamHandlersRef.current.onSentence(flushed[i], isLast);
          }
          voiceStreamHandlersRef.current.onDone();
          voiceStreamHandlersRef.current = null;
        }

        if (streamedFinalText !== null) {
          fullContent = streamedFinalText;
        }

        if (fullContent) {
          streamingWorked = true;
          // T1-10: engagement prompt only after a grounded teaching answer.
          if (streamCompleted && isPushPromptEligible({
            blocked: streamedBlocked,
            groundingState: streamedGroundingState,
            routeDecision: streamedRouteDecision,
            isFirstPersonAbstain: streamedIsFirstPersonAbstain,
            safetyNotices: streamedSafetyNotices,
            proactiveSereneMind: streamedProactiveSereneMind,
          })) {
            window.dispatchEvent(new CustomEvent('askmukthiguru:chat_response_success'));
          }
          // Commit the final streamed content to the message list
          setMessages((prev) => {
            const next = prev.map((m) =>
              m.id === streamingGuruId
                ? {
                    ...m,
                    content: fullContent,
                    intent: finalIntent,
                    citations: streamedCitations.length > 0 ? streamedCitations : undefined,
                    // Third arg deliberately `[]`, not the `teachingPreview` component
                    // state: that state is a stale closure capture from before this
                    // turn started (setTeachingPreview([]) above doesn't update it
                    // synchronously), so it can hold a PREVIOUS turn's unrelated
                    // preview. Falling back to it would attach an old, unrelated
                    // teaching card to a turn that genuinely has no evidence.
                    teachingPreview: resolveTeachingPreview(
                      streamedCitations,
                      streamedTeachingPreview,
                      [],
                    ),
                    followUpSuggestions: streamedFollowUpSuggestions.length > 0 ? streamedFollowUpSuggestions : undefined,
                    language: turnLanguage,
                    confidenceScore: streamedConfidenceScore ?? undefined,
                    confidenceReason: streamedConfidenceReason ?? undefined,
                    liveLogisticsEvents: streamedLiveLogisticsEvents.length > 0 ? streamedLiveLogisticsEvents : undefined,
                    guidancePlan: streamedGuidancePlan,
                    answerEvidence: streamedAnswerEvidence,
                    personalizationProvenance: streamedPersonalizationProvenance,
                    groundingState: streamedGroundingState,
                    faithfulnessScore: streamedFaithfulnessScore,
                    relevancyScore: streamedRelevancyScore,
                    hallucinationFlag: streamedHallucinationFlag,
                    verification: streamedVerification,
                    citationsVerified: streamedCitationsVerified,
                    orphanCitationsStripped: streamedOrphanCitationsStripped,
                    releaseManifest: streamedReleaseManifest,
                    provenanceManifest: streamedProvenanceManifest,
                    aiProvenance: streamedAiProvenance,
                    traceId: streamedTraceId,
                    latencyMs: streamedLatencyMs,
                    modelUsed: streamedModelUsed,
                    modelProvider: streamedModelProvider,
                    queryTier: streamedQueryTier,
                    isFirstPersonAbstain: streamedIsFirstPersonAbstain,
                    routeDecision: streamedRouteDecision,
                    blocked: streamedBlocked,
                    blockReason: streamedBlockReason,
                    safetyNotices: streamedSafetyNotices.length > 0 ? streamedSafetyNotices : undefined,
                    relatedClips: streamedRelatedClips.length > 0 ? streamedRelatedClips : undefined,
                    epistemicCategory: streamedEpistemicCategory,
                    comprehensionRecovery: streamedComprehensionRecovery,
                  }
                : m
            );
            messagesRef.current = next;
            return next;
          });

          setStreamingMessageId(undefined);
          setStreamingContent('');

          if (!isIncognito && !currentConversation?.isTemporary) {
            setCachedResponse(cacheKey, fullContent, streamedCitations.length > 0 ? streamedCitations : undefined);
          }

          // Update meditation step from streaming metadata
          if (streamedMedStep !== undefined) {
            setMeditationStep(streamedMedStep);
          }


          // Trigger Serene Mind based on response signals
          if (streamedBlocked) {
            if (streamedBlockReason === 'circuit_breaker_open') {
              const err = buildMessageError('circuit_breaker', fullContent);
              setMessages((prev) => [
                ...prev,
                {
                  id: generateId(),
                  role: 'guru',
                  content: fullContent,
                  timestamp: new Date(),
                  error: err,
                },
              ]);
            } else if (
              shouldGateSereneMind({
                blocked: true,
                blockReason: streamedBlockReason,
                distressLevel: streamedProactiveSereneMind?.level,
              })
            ) {
              // SEVERE/CRISIS distress only → gated Serene Mind (chat locked until completed).
              // Generic guardrail blocks fall through below with no modal and no lock.
              const prelude = t('chat.sereneMindGatePrelude', 'Sri Krishnaji teaches that every obstacle is a teacher. Please do Serene Mind now to continue. You can click the button below, or say "can you open serene mind for me" to begin.');
              setMessages((prev) => [
                ...prev,
                {
                  id: generateId(),
                  role: 'guru',
                  content: prelude,
                  timestamp: new Date(),
                },
              ]);
              setTimeout(() => {
                setIsAwaitingSereneMind(true);
                setSereneMindOnComplete(() => {
                  setIsAwaitingSereneMind(false);
                  setSereneMindOnComplete(null);
                });
openSereneMind('audio', true);
              }, 7000);
            } else {
              // Generic guardrail block (e.g. false-positive on innocuous content):
              // show the backend message gently with no modal and no chat lock.
              // The streaming message update above already set its content to fullContent.
            }
          } else if (finalIntent === 'MEDITATION' || finalIntent === 'MEDITATION_CONTINUE') {
            // Voluntary request: open without gating — user asked for it
            openSereneMind('audio');
          } else if (finalIntent === 'DISTRESS' && meditationStep > 0) {
            // Continue an already active practice only.
            openSereneMind('audio');
          }
        }
      } catch (streamErr) {
        const err = streamErr as {
          name?: string;
          errorCode?: string;
          status?: number;
          message?: string;
          quotaRemaining?: number;
          quotaTotalLimit?: number;
        };
        const wasAborted =
          err?.name === 'AbortError' || streamControllerRef.current?.signal.aborted;

        if (voiceStreamHandlersRef.current) {
          if (!wasAborted) {
            voiceStreamHandlersRef.current.onError(
              streamErr instanceof Error ? streamErr : new Error(String(streamErr))
            );
          }
          voiceStreamHandlersRef.current = null;
        }

        if (wasAborted) {
          streamAbortedByUser = true;
          streamBufferRef.current?.cancel();
          resolveVoiceTurn('');
          // User clicked Stop — keep whatever streamed, append a clear marker.
          const stopped = (fullContent || '').trimEnd() + t('chat.stoppedMarker', '\n\n_Stopped by you._');
          setMessages((prev) => {
            const next = prev.map((m) =>
              m.id === streamingGuruId ? { ...m, content: stopped } : m,
            );
            messagesRef.current = next;
            return next;
          });
          streamingWorked = true;
        } else {
          // T1-18 (UX-005): Never persist or display unlabelled teacher text on an
          // interrupted or incomplete stream. On any done-less disconnect or error,
          // discard partial content and render the safe retryable error card.
          const streamDetail = err?.message ?? '';
          const streamOffline = !navigator.onLine || /network|fetch|failed to fetch|load failed/i.test(streamDetail);
          const streamErrorCode = err?.errorCode || (streamOffline ? 'network' : undefined);
          const canFallbackToJson =
            navigator.onLine &&
            !gotFirstToken &&
            (streamErrorCode === 'network' || streamErrorCode === 'unknown');

          if (canFallbackToJson) {
            streamingWorked = false;
          } else {
            const msgError = buildMessageError(streamErrorCode, err?.message, err?.status);
            if (msgError.kind === 'quota_exceeded') {
              setQuotaExceeded(true);
              setQuotaMeta({
                remaining: err?.quotaRemaining,
                totalLimit: err?.quotaTotalLimit,
                retryAfterSeconds: (err as { retryAfterSeconds?: number })?.retryAfterSeconds,
              });
            }
            if (msgError.kind === 'context_exhausted') {
              setConversationContextExhausted(true);
              setInputValue(textToSend.trim());
            }
            setMessages((prev) => {
              const next = prev.map((m) =>
                m.id === streamingGuruId
                  ? { ...m, content: '', error: msgError }
                  : m,
              );
              messagesRef.current = next;
              return next;
            });
            streamingWorked = true;
            chatErrorBus.publishFromMessage(msgError, streamingGuruId);
          }
        }
      } finally {
        removeScopeAbortListener?.();
        clearInterval(checkpointInterval);
        streamBufferRef.current?.cancel();
        streamBufferRef.current = null;
        setIsStreaming(false);
        setStreamingMessageId(undefined);
        setStreamingContent('');
        setShowPipeline(false);
        setPipelineSteps([]);
        setShowInstantPill(false);
        setPendingQuery('');
        setPipelineHeartbeat(false);
        streamControllerRef.current = null;
        currentJobIdRef.current = null;
        isSubmittingRef.current = false;
        if (inputRef.current) {
          inputRef.current.focus();
        }
        try {
          if (historyScope && isCurrentChatHistoryScope(historyScope)) {
            if (checkpointKey) sessionStorage.removeItem(checkpointKey);
          }
        } catch {
          // Storage can be unavailable in hardened browser modes.
        }
      }
    }

    if (!historyScope || !isCurrentChatHistoryScope(historyScope)) {
      resolveVoiceTurn('');
      return;
    }

    if (streamingWorked) {
      if (contextExhaustedThisTurn) {
        resolveVoiceTurn('');
        isSubmittingRef.current = false;
        return;
      }
      if (!fullContent.trim()) {
        resolveVoiceTurn('');
      }

      // Only a genuinely completed, non-blocked response may propose memories.
      // queueMemoryExtraction is itself feature-flagged and checks the active
      // consent receipt before persisting any transcript payload. Incognito,
      // blocked/crisis, aborted, failed and partial streams never enqueue.
      if (streamCompleted && !streamedBlocked && !streamAbortedByUser) {
        if (!isIncognito && fullContent.trim() && userMessage.content.trim()) {
          void queueMemoryExtraction({
            userMessage: userMessage.content,
            assistantMessage: fullContent,
            conversationId: requestSessionId,
          }, historyScope).catch(() => {
            // Memory enrichment is best-effort and must never break chat.
          });
        }
        hapticAudio.playCompletionChime();
      }
      // Drain unconditionally so queued messages are not stranded on
      // abort, block, error, or context-exhausted paths.
      drainNextQueuedMessage();
      isSubmittingRef.current = false;
      return;
    }

    // Remove the empty streaming bubble if it was added
    setMessages((prev) => prev.filter((m) => m.id !== streamingGuruId || m.content !== ''));
    setIsTyping(true);

    try {
      const lastSereneMindAt = isIncognito ? undefined : getLastCompletedMeditationTimestamp();
      const response = await sendMessage(
        requestHistory,
        aiText,  // translated (English) text sent to AI
        meditationStep,
        requestSummary,
        requestSessionId,
        lastSereneMindAt,
        seekerContext || undefined,
        isIncognito,
        undefined,
        undefined,
        responsePreferences,
        attachmentContext,
        turnLanguage,
        options.personalizeTeaching,
        historyScope,
      );

      if (!isCurrentChatHistoryScope(historyScope)) {
      resolveVoiceTurn('');
      return;
    }
      setIsTyping(false);

      if (isAwaitingSereneMind) {
        // If we are awaiting Serene Mind, we only allow MEDITATION/MEDITATION_CONTINUE intent
        if (response.intent === 'MEDITATION' || response.intent === 'MEDITATION_CONTINUE') {
          openSereneMind('audio', true);
          resolveVoiceTurn('');
        } else {
          const blockedMsg: Message = {
            id: generateId(),
            role: 'guru',
            content: t('chat.sereneMindGateShort', 'Please do Serene Mind now to continue. You can click the button below, or say "can you open serene mind for me" to begin.'),
            timestamp: new Date(),
          };
          setMessages((prev) => [...prev, blockedMsg]);
        }
        return;
      }

      if (response.blocked && response.blockReason) {
        const blockedMessage: Message = {
          id: generateId(),
          role: 'guru',
          content: response.content || t('chat.messageBlocked', 'Message blocked: {{reason}}', { reason: response.blockReason }),
          timestamp: new Date(),
          blocked: true,
          blockReason: response.blockReason,
          groundingState: response.groundingState ?? 'safety_redirect',
        };
        pendingRevealMessageIdRef.current = blockedMessage.id;
        userScrolledUpRef.current = false;
        setMessages((prev) => [...prev, blockedMessage]);
        // Gate (modal + chat lock) only for backend SEVERE/CRISIS distress.
        // Generic guardrail blocks show the message above with no modal.
        if (
          shouldGateSereneMind({
            blocked: true,
            blockReason: response.blockReason,
            distressLevel: response.proactiveSereneMind?.level,
          })
        ) {
          openSereneMind('audio', true);
        }
      } else {
        const responseError = response.errorCode
          ? buildMessageError(response.errorCode, response.error, response.status)
          : undefined;
        if (responseError?.kind === 'context_exhausted') {
          setConversationContextExhausted(true);
          setInputValue(textToSend.trim());
        }
        if (responseError?.kind === 'quota_exceeded') {
          setQuotaExceeded(true);
          setQuotaMeta({
            remaining: response.quotaRemaining,
            totalLimit: response.quotaTotalLimit,
            retryAfterSeconds: (response as { retryAfterSeconds?: number }).retryAfterSeconds,
          });
        }
        const guruMessageId = generateId();
        if (responseError) {
          // The in-message error card owns this error; tagging it with the
          // message id keeps the top banner from repeating it (P1-3).
          chatErrorBus.publishFromMessage(responseError, guruMessageId);
        }

        const guruMessage: Message = {
          id: guruMessageId,
          role: 'guru',
          // If the backend returned an error and no content, show a friendly fallback instead of an empty bubble.
          content: response.content || (response.errorCode
            ? t('chat.answerUnavailable', "AskMukthiGuru can't answer right now. Please try again in a moment.")
            : ''),
          language: turnLanguage,
          timestamp: new Date(),
          citations: response.citations && response.citations.length > 0 ? response.citations : undefined,
          teachingPreview: teachingPreviewsFromCitations(response.citations),
          error: responseError,
          followUpSuggestions: response.followUpSuggestions && response.followUpSuggestions.length > 0 ? response.followUpSuggestions : undefined,
          liveLogisticsEvents: response.liveLogisticsEvents && response.liveLogisticsEvents.length > 0 ? response.liveLogisticsEvents : undefined,
          guidancePlan: response.guidancePlan ?? null,
          answerEvidence: response.answerEvidence ?? null,
          personalizationProvenance: response.personalizationProvenance ?? null,
          groundingState: response.groundingState ?? (responseError ? 'system_error' : 'abstained'),
          faithfulnessScore: response.faithfulnessScore ?? null,
          relevancyScore: response.relevancyScore ?? null,
          hallucinationFlag: response.hallucinationFlag ?? null,
          verification: response.verification ?? null,
          citationsVerified: response.citationsVerified ?? null,
          orphanCitationsStripped: response.orphanCitationsStripped ?? null,
          releaseManifest: response.releaseManifest ?? null,
          provenanceManifest: response.provenanceManifest ?? null,
          aiProvenance: response.aiProvenance ?? null,
          traceId: response.traceId ?? null,
          latencyMs: response.latencyMs ?? null,
          modelUsed: response.modelUsed ?? null,
          modelProvider: response.modelProvider ?? null,
          queryTier: response.queryTier ?? null,
          isFirstPersonAbstain: response.isFirstPersonAbstain ?? null,
          routeDecision: response.routeDecision ?? null,
          blocked: response.blocked ?? false,
          blockReason: response.blockReason ?? null,
          safetyNotices:
            response.safetyNotices && response.safetyNotices.length > 0
              ? response.safetyNotices
              : undefined,
          relatedClips: response.relatedClips?.length ? response.relatedClips : undefined,
          epistemicCategory: response.epistemicCategory ?? null,
          comprehensionRecovery: response.comprehensionRecovery ?? null,
        };
        pendingRevealMessageIdRef.current = guruMessageId;
        userScrolledUpRef.current = false;
        setMessages((prev) => {
          const next = [...prev, guruMessage];
          messagesRef.current = next;
          return next;
        });
        if (!responseError) {
          jsonCompletedSuccessfully = !response.blocked && Boolean(response.content);
          if (!isIncognito && !currentConversation?.isTemporary) {
            setCachedResponse(cacheKey, response.content, guruMessage.citations);
          }
          if (response.content && isPushPromptEligible({
            blocked: response.blocked,
            groundingState: response.groundingState,
            routeDecision: response.routeDecision,
            isFirstPersonAbstain: response.isFirstPersonAbstain,
            safetyNotices: response.safetyNotices,
            proactiveSereneMind: response.proactiveSereneMind,
          })) {
            window.dispatchEvent(new CustomEvent('askmukthiguru:chat_response_success'));
          }
        }

        if (response.meditationStep !== undefined) {
          setMeditationStep(response.meditationStep);
        }

        if (response.intent === 'MEDITATION' || response.intent === 'MEDITATION_CONTINUE') {
          // Voluntary request: non-gated
          openSereneMind('audio');
        } else if (response.intent === 'DISTRESS' && meditationStep > 0) {
          // Continue an already active practice only.
          openSereneMind('audio');
        }
      }

    } catch (error) {
    console.error('Error getting response:', error);

    const errObj = error as {
      errorCode?: string;
      status?: number;
      message?: string;
      quotaRemaining?: number;
      quotaTotalLimit?: number;
      retryAfterSeconds?: number;
    };
    const isOffline = !navigator.onLine || String(error).toLowerCase().includes('network') || String(error).toLowerCase().includes('fetch');
    const msgError = buildMessageError(
      errObj?.errorCode || (isOffline ? 'network' : 'unknown'),
      errObj?.message || (error instanceof Error ? error.message : String(error)),
      errObj?.status,
    );
    if (msgError.kind === 'quota_exceeded') {
      setQuotaExceeded(true);
      setQuotaMeta({
        remaining: errObj?.quotaRemaining,
        totalLimit: errObj?.quotaTotalLimit,
        retryAfterSeconds: errObj?.retryAfterSeconds,
      });
    }

    const fallbackId = generateId();
    chatErrorBus.publishFromMessage(msgError, fallbackId);

    const fallbackMsg: Message = {
      id: fallbackId,
      role: 'guru',
      content: '',
      timestamp: new Date(),
      error: msgError,
    };
    setMessages((prev) => {
      const next = [...prev, fallbackMsg];
      messagesRef.current = next;
      return next;
    });
  } finally {
    setIsTyping(false);
    setShowInstantPill(false);
    isSubmittingRef.current = false;
    // Drain unconditionally — queued messages must not be stranded by errors.
    drainNextQueuedMessage();
  }
};

// Stable identity for a ~600-line handler whose closure spans most of this
// component's state. A literal dep array here would be wrong the first time
// anyone edits the body; the latest-ref indirection keeps the callback
// referentially stable (so useChatShortcuts / runSlashCommand / memoised
// children don't re-subscribe every render) while always calling fresh state.
const submitImplRef = useRef(submitImpl);
submitImplRef.current = submitImpl;
const handleSubmit = useCallback(
  (e?: SubmitEvent, overrideText?: string, options: SubmitOptions = {}) =>
    submitImplRef.current(e, overrideText, options),
  [],
);
voiceSubmitRef.current = (text) => {
  const fakeEvent = { preventDefault: () => {} } as React.FormEvent;
  handleSubmit(fakeEvent, text, { forceImmediate: true, bypassCache: false });
};

const [isVoiceModeOpen, setIsVoiceModeOpen] = useState(false);

const handleVoiceSendMessage = useCallback(
  async (text: string, streamHandlers?: VoiceStreamHandlers, signal?: AbortSignal): Promise<string> => {
    voiceStreamHandlersRef.current = streamHandlers ?? null;
    return new Promise((resolve) => {
      let settled = false;
      const finish = (value: string) => {
        if (settled) return;
        settled = true;
        signal?.removeEventListener('abort', onAbort);
        resolve(value);
      };
      const onAbort = () => {
        streamControllerRef.current?.abort();
        if (voiceResponseResolverRef.current === finish) {
          voiceResponseResolverRef.current = null;
        }
        voiceStreamHandlersRef.current = null;
        finish('');
      };
      if (signal?.aborted) {
        onAbort();
        return;
      }
      signal?.addEventListener('abort', onAbort, { once: true });
      voiceResponseResolverRef.current = finish;
      const fakeEvent = { preventDefault: () => {} } as React.FormEvent;
      handleSubmit(fakeEvent, text, { forceImmediate: true, bypassCache: false });
    });
  },
  [handleSubmit],
);

const voiceConversation = useVoiceConversation({
  onSendMessage: handleVoiceSendMessage,
  language: currentLanguage,
  speaker: profile.speaker || profile.preferredVoice || 'priya',
  autoLoop: true,
});

const handleOpenVoiceMode = useCallback(() => {
  unlockAudioPlayback();
  isVoiceModeOpenRef.current = true;
  setIsVoiceModeOpen(true);
  hasUserInteractedRef.current = true;
  voiceConversation.startSession();
}, [voiceConversation]);

const handleCloseVoiceMode = useCallback(() => {
  isVoiceModeOpenRef.current = false;
  setIsVoiceModeOpen(false);
  voiceStreamHandlersRef.current = null;
  voiceConversation.endSession();
  if (voiceResponseResolverRef.current) {
    voiceResponseResolverRef.current = null;
  }
}, [voiceConversation]);


const handleSendNowQueued = useCallback((id: string) => {
  const target = queuedMessagesRef.current.find((m) => m.id === id);
  if (!target) return;
  queuedMessagesRef.current = queuedMessagesRef.current.filter((m) => m.id !== id);
  setQueuedMessages((prev) => prev.filter((m) => m.id !== id));
  streamControllerRef.current?.abort();
  if (currentJobIdRef.current) {
    fetch(`${BACKEND_URL}/api/jobs/${currentJobIdRef.current}`, { method: 'DELETE' }).catch(() => {});
  }
  setIsTyping(false);
  setIsStreaming(false);
  submitImplRef.current(undefined, target.text, {
    forceImmediate: true,
    languageOverride: target.language,
    attachmentOverride: target.attachedFiles,
    baseMessages: messagesRef.current,
  });
}, []);

const handleEditQueued = useCallback((id: string) => {
  const target = queuedMessagesRef.current.find((m) => m.id === id);
  if (!target) return;
  // Preserve the queued turn's language when editing. The selector visibly follows
  // the restored language, but this does not persist a profile preference change.
  if (target.language) {
    setCurrentLanguage(target.language);
    setAILanguage(target.language);
  }
  setInputValue(target.text);
  if (target.attachedFiles) {
    setAttachedFiles(target.attachedFiles.map((f) => ({ id: crypto.randomUUID(), ...f })));
  }
  queuedMessagesRef.current = queuedMessagesRef.current.filter((m) => m.id !== id);
  setQueuedMessages((prev) => prev.filter((m) => m.id !== id));
  inputRef.current?.focus();
}, []);

const handleRemoveQueued = useCallback((id: string) => {
  queuedMessagesRef.current = queuedMessagesRef.current.filter((m) => m.id !== id);
  setQueuedMessages((prev) => prev.filter((m) => m.id !== id));
}, []);

const handleClearAllQueued = useCallback(() => {
  queuedMessagesRef.current = [];
  setQueuedMessages([]);
}, []);

const handleSuggestionClick = (text: string) => {
  // On mobile, show a preview bottom-sheet so the user can see/edit the full
  // prompt before sending. On desktop, populate the composer directly.
  if (isMobile) {
    setPendingStarterPreview(text);
    return;
  }
  setInputValue(text);
  if (inputRef.current) {
    inputRef.current.focus();
    // Move caret to end
    const len = text.length;
    inputRef.current.setSelectionRange?.(len, len);
  }
};

const confirmStarterPreview = () => {
  const text = pendingStarterPreview ?? '';
  setPendingStarterPreview(null);
  setInputValue(text);
  requestAnimationFrame(() => {
    const fakeEvent = { preventDefault: () => {} } as React.FormEvent;
    handleSubmit(fakeEvent, text, { bypassCache: true });
  });
};

const cancelStarterPreview = () => {
  setPendingStarterPreview(null);
};

const handleInlineAction = (query: string) => {
  setInputValue(query);
  if (inputRef.current) {
    inputRef.current.focus();
  }
  requestAnimationFrame(() => {
    const fakeEvent = { preventDefault: () => {} } as React.FormEvent;
    handleSubmit(fakeEvent, query, { bypassCache: true });
  });
};

// Explicit opt-in (T-B14): the seeker asked to personalize one served teaching.
// If unauthenticated, prompts sign-in. If 0 memories, prompts Second Brain onboarding.
// Otherwise passes clip reference to PersonalizeStage.
const handlePersonalizeTeaching = useCallback(
  async (ref: PersonalizeTeachingRef) => {
    // Guard against accidental double-fire while a response is already in flight.
    if (isStreaming || isTyping) return;

    if (!hasAuthenticatedSession) {
      setPersonalizeModalMode('auth_required');
      setShowPersonalizeModal(true);
      return;
    }

    const hasMemories = await memoryApi.hasSavedMemories();
    if (!hasMemories) {
      setPersonalizeModalMode('memory_empty');
      setShowPersonalizeModal(true);
      return;
    }

    const fakeEvent = { preventDefault: () => {} } as React.FormEvent;
    handleSubmit(fakeEvent, PERSONALIZE_TEACHING_PROMPT, {
      bypassCache: true,
      personalizeTeaching: ref,
    });
  },
  [isStreaming, isTyping, hasAuthenticatedSession, handleSubmit]
);

// ── Regenerate last guru response ─────────────────────────────────
const handleRegenerate = useCallback(() => {
  if (isStreaming || isTyping) return;
  // Capture last user text BEFORE mutating messages state
  const lastUserIdx = (() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'user') return i;
    }
    return -1;
  })();
  const lastUserMsg = lastUserIdx >= 0 ? messages[lastUserIdx] : undefined;
  if (!lastUserMsg) return;
  const lastGuruIdx = (() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'guru') return i;
    }
    return -1;
  })();
  const baseMessages = lastGuruIdx >= 0
    ? messages.filter((_, i) => i !== lastGuruIdx)
    : messages;
  const historyMessages = baseMessages.slice(0, lastUserIdx);
  const fakeEvent = { preventDefault: () => { } } as React.FormEvent;
  handleSubmit(fakeEvent, lastUserMsg.content, {
    appendUser: false,
    baseMessages,
    historyMessages,
    bypassCache: true,
    // Forward the personalize ref if this was a personalize turn; ordinary
    // messages have no ref and resubmit exactly as before.
    ...(lastUserMsg.personalizeTeaching ? { personalizeTeaching: lastUserMsg.personalizeTeaching } : {}),
  });
}, [isStreaming, isTyping, messages, handleSubmit]);
// ─────────────────────────────────────────────────────────────────

useEffect(() => {
  const retryLastMessage = () => handleRegenerate();
  window.addEventListener('chat:retry-last', retryLastMessage);
  return () => window.removeEventListener('chat:retry-last', retryLastMessage);
}, [handleRegenerate]);

// Legacy fallback (kept for API stability): copy message text into composer.
// No longer wired into MessageList — inline edit (handleSubmitEdit) is preferred.

// ── Inline edit: replace a past user message and regenerate from there ──
const handleSubmitEdit = useCallback((messageId: string, newContent: string) => {
  if (isStreaming || isTyping) return;
  const idx = messages.findIndex((m) => m.id === messageId);
  if (idx < 0) return;
  const updatedUserMsg: Message = { ...messages[idx], content: newContent, timestamp: new Date() };
  // Keep history up to (but not including) the edited message; we'll resubmit it.
  const baseMessages = [...messages.slice(0, idx), updatedUserMsg];
  const historyMessages = messages.slice(0, idx);
  const fakeEvent = { preventDefault: () => { } } as React.FormEvent;
  handleSubmit(fakeEvent, newContent, {
    appendUser: false,
    baseMessages,
    historyMessages,
    bypassCache: true,
    // Locale-proof identity gate: the persisted ref on the original message
    // identifies a personalize turn — never compare against the English
    // prompt text, which does not survive translation.
    ...(messages[idx].personalizeTeaching
      ? { personalizeTeaching: messages[idx].personalizeTeaching }
      : {}),
  });
}, [isStreaming, isTyping, messages, handleSubmit]);

const handleNewConversation = useCallback(async (continuationSummary?: string) => {
  const wasTemp = isIncognito || currentConversation?.isTemporary;
  // Already on a fresh chat (nothing asked yet): reuse it instead of piling up empty ones.
  // Click handlers pass an event as the first argument, so only a string counts as a summary.
  if (typeof continuationSummary !== 'string' && !wasTemp && messages.length > 0 && messages.every((m) => m.role !== 'user')) {
    setInputValue('');
    return;
  }
  stopSpeaking();
  if (isIncognito) {
    clearResponseCache();
    try {
      if (checkpointKey) sessionStorage.removeItem(checkpointKey);
    } catch { /* sessionStorage may be unavailable in private browsing */ }
    setIsIncognito(false);
    setIncognitoMode(false);
  }
  const newConversation = createNewConversation();
  const safeContinuationSummary = wasTemp ? undefined : continuationSummary;

  const welcomeMessage: Message = {
    id: generateId(),
    role: 'guru',
    content: buildPersonalisedWelcome(profile.prePracticeLog, selected?.slug, (() => {
      try {
        const sessions = loadMeditationSessions();
        const last = sessions.filter(s => s.completed).sort((a, b) =>
          (b.completedAt ?? b.startedAt).getTime() - (a.completedAt ?? a.startedAt).getTime()
        )[0];
        return last?.mood;
      } catch { return undefined; }
    })()),
    timestamp: new Date(),
    isWelcome: true,
  };

  newConversation.messages = [welcomeMessage];
  newConversation.preview = getConversationPreview([welcomeMessage]);
  if (safeContinuationSummary?.trim()) {
    newConversation.summary = safeContinuationSummary.trim().slice(0, 4000);
  }

  await saveConversation(newConversation, true, historyScope);

  setCurrentConversation(newConversation);
  await setCurrentConversationId(newConversation.id, historyScope);
  setMessages([welcomeMessage]);
  setConversationContextExhausted(false);
  pendingRevealMessageIdRef.current = null;
  revealedMessageIdsRef.current.clear();
  userScrolledUpRef.current = false;
  lastScrollTopRef.current = 0;
  setShowScrollFab(false);
  setUnreadCount(0);
  setInputValue('');
  setRefreshTrigger(prev => prev + 1);
}, [stopSpeaking, isIncognito, currentConversation?.isTemporary, messages, profile.prePracticeLog, selected?.slug, historyScope, checkpointKey]);

const handleNewIncognitoConversation = async () => {
  stopSpeaking();
  clearResponseCache();
  try {
    if (checkpointKey) sessionStorage.removeItem(checkpointKey);
  } catch { /* sessionStorage may be unavailable in private browsing */ }
  setIsIncognito(true);
  setIncognitoMode(true);
  const newConversation = createNewConversation({ temporary: true });

  const welcomeMessage: Message = {
    id: generateId(),
    role: 'guru',
    content: t('chat.incognitoWelcome', 'This temporary chat is not saved to your chat history, personal memory, or wisdom map. Your message is still processed to provide a response. What would you like to explore?'),
    timestamp: new Date(),
  };

  newConversation.messages = [welcomeMessage];
  newConversation.preview = t('chat.incognito', 'Incognito');

  setCurrentConversation(newConversation);
  setMessages([welcomeMessage]);
  setConversationContextExhausted(false);
  pendingRevealMessageIdRef.current = null;
  revealedMessageIdsRef.current.clear();
  userScrolledUpRef.current = false;
  lastScrollTopRef.current = 0;
  setShowScrollFab(false);
  setUnreadCount(0);
  setRefreshTrigger(prev => prev + 1);
};

const handleCloseIncognito = async () => {
  stopSpeaking();
  clearResponseCache();
  try {
    if (checkpointKey) sessionStorage.removeItem(checkpointKey);
  } catch { /* sessionStorage may be unavailable in private browsing */ }
  setIsIncognito(false);
  setIncognitoMode(false);
  await handleNewConversation();
};

const handleSelectConversation = useCallback(async (conversation: Conversation) => {
  stopSpeaking();
  if (isIncognito) {
    clearResponseCache();
    try {
      if (checkpointKey) sessionStorage.removeItem(checkpointKey);
    } catch { /* sessionStorage may be unavailable in private browsing */ }
    setIsIncognito(false);
    setIncognitoMode(false);
  }
  setCurrentConversation(conversation);
  await setCurrentConversationId(conversation.id, historyScope);
  setMessages(conversation.messages);
  setConversationContextExhausted(false);
  pendingRevealMessageIdRef.current = null;
  revealedMessageIdsRef.current.clear();
  userScrolledUpRef.current = false;
  // Scroll to bottom when switching conversations
  isNearBottomRef.current = true;
  requestAnimationFrame(() => {
    if (scrollContainerRef.current) {
      programmaticScrollRef.current = true;
      scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight;
      lastScrollTopRef.current = scrollContainerRef.current.scrollTop;
      requestAnimationFrame(() => {
        programmaticScrollRef.current = false;
      });
    }
  });
}, [stopSpeaking, isIncognito, historyScope, checkpointKey]);

// Deep link: /chat?conversation=<id>. ChatPage's multi-device "Continue here"
// prompt navigates to this URL while /chat is already mounted, so React Router
// only swaps the query string — nothing remounts. Without this effect the
// param was read by nobody and the button silently did nothing.
// The param is consumed (stripped) once applied, so a later manual switch
// isn't yanked back to it.
const requestedConversationId = searchParams.get('conversation');
useEffect(() => {
  if (!requestedConversationId) return;
  let cancelled = false;
  (async () => {
    const conv = await loadConversation(requestedConversationId, historyScope);
    if (cancelled || !conv) return;
    await handleSelectConversation(conv);
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete('conversation');
        return next;
      },
      { replace: true },
    );
  })();
  return () => { cancelled = true; };
}, [requestedConversationId, handleSelectConversation, historyScope, setSearchParams]);

const handleDeleteConversation = async (id: string) => {
  await deleteConversation(id, historyScope);
  window.dispatchEvent(new CustomEvent('conversation:updated'));
  if (currentConversation?.id === id) {
    await handleNewConversation();
  }
};

const handleExportConversation = useCallback(() => {
  if (isIncognito || currentConversation?.isTemporary) {
    return;
  }
  if (!currentConversation || messages.length === 0) {
    toast({ title: t('chat.noSources'), description: t('chat.sendMessageFirst', 'Send a message first.') });
    return;
  }
  try {
    const filename = downloadConversationAsMarkdown({ ...currentConversation, messages });
    toast({ title: t('chat.exportMarkdown'), description: filename });
  } catch (err) {
    toast({
      title: t('common.error'),
      description: err instanceof Error ? err.message : t('chat.exportFailed', 'Could not save the file.'),
      variant: 'destructive',
    });
  }
}, [currentConversation, messages, isIncognito, toast, t]);

const runSlashCommand = useCallback(
  (id: SlashCommandId) => {
    setInputValue('');
    requestAnimationFrame(() => inputRef.current?.focus());
    switch (id) {
      case 'serene':
        openSereneMind();
        break;
      case 'meditate':
        setShowGuidedMeditation(true);
        break;
      case 'retry':
        handleRegenerate();
        break;
      case 'share':
        if (messages.some((m) => m.role === 'guru')) setShowQuickWisdomCard(true);
        else toast({ title: t('chat.noAnswerYet', 'No answer yet'), description: t('chat.askSomethingFirst', 'Ask something first.') });
        break;
      case 'clear':
        handleNewConversation();
        break;
      case 'lang':
        toast({ title: t('chat.languagePicker', 'Language picker'), description: t('chat.languagePickerHint', 'Use the globe icon below the input.') });
        break;
      case 'teach':
        // Prefill the composer so the user can type the concept they want explained.
        setInputValue('Please explain step-by-step: ');
        requestAnimationFrame(() => {
          const ta = inputRef.current;
          if (ta) {
            ta.focus();
            ta.setSelectionRange(ta.value.length, ta.value.length);
          }
        });
        break;
      case 'reflect':
        // Inject a reflection-question request as a user message immediately.
        handleSubmit(
          { preventDefault: () => {} } as React.FormEvent,
          'Give me a reflection question based on our conversation so far.',
        );
        break;
    }
  },
  [handleRegenerate, handleNewConversation, handleSubmit, messages, openSereneMind, toast],
);



const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
  // Up-arrow (when input empty) recalls the last user message into the draft.
  if (e.key === 'ArrowUp' && !inputValue) {
    const lastUser = [...messages].reverse().find((m) => m.role === 'user');
    if (lastUser) {
      e.preventDefault();
      setInputValue(lastUser.content);
      // After state flush, move caret to end + autosize
      requestAnimationFrame(() => {
        const ta = inputRef.current;
        if (ta) {
          ta.style.height = '36px';
          ta.style.height = `${Math.min(ta.scrollHeight, 128)}px`;
          ta.setSelectionRange(ta.value.length, ta.value.length);
        }
      });
    }
  }
  // PromptInputTextarea (ai-elements/prompt-input.tsx) owns Enter, Shift+Enter and IME handling;
  // Ctrl/Cmd+Enter is handled by useChatShortcuts. Do NOT add a second submit path here:
  // it double-submits and blocks the textarea's native form submission.
};

// ── Keyboard shortcuts (Ctrl+Enter / Ctrl+Shift+O / Ctrl+/) ──────
useChatShortcuts({
  onSubmit: () => {
    if (inputValue.trim() && !isTyping && !isStreaming) {
      handleSubmit({ preventDefault: () => { } } as React.FormEvent);
    }
  },
  onNewChat: handleNewConversation,
  onFocusInput: () => inputRef.current?.focus(),
});

// ── Left-edge swipe opens mobile conversation sheet (D20) ────────
useSwipeGesture({
  edgeOnly: true,
  onSwipeRight: () => setShowMobileSheet(true),
  enabled: !showMobileSheet,
});

const latestReply = messages[messages.length - 1];
const feedbackEvidenceId = latestReply?.role === 'guru' && !latestReply.blocked
  ? latestReply.citations?.[0]?.evidenceId : undefined;
const isLandingMode = messages.length <= 1 && messages[0]?.role === 'guru';

// Measure actual bottom composer dock height (including safe-area + --cookie-banner-h + drafts/queues)
// so message scrolling always clears Retry buttons, citations, and final lines.
useEffect(() => {
  if (isLandingMode) {
    setDockHeightPx(0);
    const scrollLandingComposerClear = () => {
      const rootStyle = typeof window !== 'undefined' ? getComputedStyle(document.documentElement) : null;
      const cookieVar = rootStyle
        ? Number.parseFloat(rootStyle.getPropertyValue('--cookie-banner-h') || '0') || 0
        : 0;
      if (cookieVar > 0) {
        requestAnimationFrame(() => {
          inputRef.current?.closest('form')?.scrollIntoView?.({ block: 'nearest' });
        });
      }
    };
    scrollLandingComposerClear();
    let landingStyleObserver: MutationObserver | undefined;
    if (typeof MutationObserver !== 'undefined') {
      landingStyleObserver = new MutationObserver(() => scrollLandingComposerClear());
      landingStyleObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['style'] });
    }
    window.addEventListener('resize', scrollLandingComposerClear);
    return () => {
      landingStyleObserver?.disconnect();
      window.removeEventListener('resize', scrollLandingComposerClear);
    };
  }
  const dock = composerDockRef.current;
  if (!dock) return;

  const measureDock = () => {
    const computed = typeof window !== 'undefined' ? getComputedStyle(dock) : null;
    const rootStyle = typeof window !== 'undefined' ? getComputedStyle(document.documentElement) : null;
    const cookieVar = rootStyle
      ? Number.parseFloat(rootStyle.getPropertyValue('--cookie-banner-h') || '0') || 0
      : 0;
    const padBottom = computed ? Number.parseFloat(computed.paddingBottom || '0') || 0 : 0;
    const rawHeight = Math.max(dock.getBoundingClientRect().height, dock.offsetHeight || 0);
    const missingCookiePad = cookieVar > 0 && padBottom < cookieVar - 1 ? cookieVar - padBottom : 0;
    setDockHeightPx(rawHeight > 0 ? rawHeight + missingCookiePad : cookieVar);
  };

  measureDock();
  let ro: ResizeObserver | undefined;
  if (typeof ResizeObserver !== 'undefined') {
    ro = new ResizeObserver(() => measureDock());
    ro.observe(dock);
  }
  let styleObserver: MutationObserver | undefined;
  if (typeof MutationObserver !== 'undefined') {
    styleObserver = new MutationObserver(() => measureDock());
    styleObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['style'] });
  }
  window.addEventListener('resize', measureDock);
  window.addEventListener('askmukthiguru:cookie_consent_changed', measureDock);
  window.addEventListener('askmukthiguru:consent-updated', measureDock);
  return () => {
    ro?.disconnect();
    styleObserver?.disconnect();
    window.removeEventListener('resize', measureDock);
    window.removeEventListener('askmukthiguru:cookie_consent_changed', measureDock);
    window.removeEventListener('askmukthiguru:consent-updated', measureDock);
  };
}, [isLandingMode]);

// NEW-A11Y-6 (A11Y-08): sending swaps the landing composer for the chat composer
// (the old one unmounts behind an exit animation), and a click on Send disables
// the button; either leaves focus on <body>. When a send finishes and nothing
// holds focus, return it to the new composer as soon as it is mounted (bounded
// wait). A seeker who moved focus elsewhere on purpose keeps it.
useEffect(() => {
  if (isTyping || isStreaming || messages.length === 0) return;
  // Query the DOM, not inputRef: the landing and chat composers share that ref, and
  // the landing one unmounting late can null it after the new one has set it.
  return focusWhenFree(() => document.querySelector<HTMLElement>('textarea[name="message"]'));
}, [isTyping, isStreaming, isLandingMode, messages.length]);
const thinkingVisible =
  showInstantPill ||
  showPipeline ||
  isTyping ||
  (isStreaming && streamingContent === '');

const previousThinkingVisibleRef = useRef(false);
useEffect(() => {
  if (!thinkingVisible) {
    previousThinkingVisibleRef.current = false;
    return;
  }
  if (previousThinkingVisibleRef.current) return;
  previousThinkingVisibleRef.current = true;

  // The thinking indicator is rendered below the message list. A newly sent
  // message can therefore push it below the viewport even though the user was
  // already at the bottom. Explicitly reveal the indicator when it first
  // appears; this also makes the instant pill visible during slow translation,
  // queueing, and first-token latency.
  requestAnimationFrame(() => {
    if (userScrolledUpRef.current) return;
    const container = scrollContainerRef.current;
    if (container) {
      programmaticScrollRef.current = true;
      container.scrollTop = container.scrollHeight;
      lastScrollTopRef.current = container.scrollTop;
      requestAnimationFrame(() => {
        programmaticScrollRef.current = false;
      });
    }
  });
}, [thinkingVisible]);

return (
  <div className="flex-1 min-h-0 flex bg-background relative overflow-hidden">
    {/* Calm solid background behind the conversation content. */}
    <div className="fixed inset-0 bg-background pointer-events-none" />

    {/* Desktop Sidebar */}
    <DesktopSidebar
      isCollapsed={sidebarCollapsed}
      onToggleCollapse={toggleSidebar}
      onNewConversation={handleNewConversation}
      onNewIncognitoConversation={handleNewIncognitoConversation}
      onOpenSereneMind={() => openSereneMind()}
      onSelectConversation={handleSelectConversation}
      onDeleteConversation={handleDeleteConversation}
      currentConversationId={isIncognito || currentConversation?.isTemporary ? undefined : currentConversation?.id}
      historyScope={historyScope}
    />

    {/* Main Chat Area */}
    {/* Incognito gets a persistent tint across the whole surface (header, messages,
        composer) — not just the header pill — so the mode reads as unmissable while active. */}
    <div className={`flex-1 flex flex-col min-w-0 min-h-0 relative z-10 ${isIncognito ? 'bg-amber-950/[0.03] dark:bg-amber-950/[0.1]' : ''}`}>
      {/* Header */}
      <ChatHeader
        onClearChat={handleNewConversation}
        onOpenMobileMenu={() => setShowMobileSheet(true)}
        onExport={isIncognito || currentConversation?.isTemporary ? undefined : handleExportConversation}
        onOpenSources={() => setSourcesPanelOpen(true)}
        sourcesCount={uniqueSourcesCount}
        hasMessages={messages.some(m => m.role === 'user')}
        isIncognito={isIncognito}
        onCloseIncognito={handleCloseIncognito}
        isPersonalized={hasAuthenticatedSession && !isIncognito}
        isHandsFreeVoice={isHandsFreeVoice}
        responsePreferences={responsePreferences}
        onResponsePreferencesChange={updateResponsePreferences}
        onResetResponsePreferences={resetResponsePreferences}
        onOpenMemorySettings={() => setMemorySettingsOpen(true)}
        memoryActive={memoryConsent}
        onOpenVoiceMode={handleOpenVoiceMode}
      />


      {/* Global chat error banner */}
      <ChatErrorBanner onRetry={handleRegenerate} onStartNewChat={async () => {
        if (isIncognito || currentConversation?.isTemporary) {
          await handleNewConversation();
          return;
        }
        const priorMessages = messages;
        let continuationSummary = currentConversation?.summary?.trim() || '';
        if (!continuationSummary && priorMessages.some((m) => m.role === 'user')) {
          // T1-19: no client summary call; local, user-text-only fallback.
          continuationSummary = priorMessages
            .filter((m) => m.role === 'user')
            .slice(-5)
            .map((m) => m.content.trim())
            .filter(Boolean)
            .join('\n');
        }
        await handleNewConversation(continuationSummary);
      }} />

      {/* EU AI Act Article 50(1) Transparency Banner */}
      <div
        role="status"
        aria-live="polite"
        aria-atomic="true"
        className="sr-only"
        data-testid="chat-live-region"
      >
        {answerAnnouncement}
      </div>

      {/* Daily Mood Check-In & Journey Banner (Landing Mode only) */}
      <MoodBanner isLandingMode={isLandingMode} />

      {/* Personalized Spiritual Memory Opt-In Banner */}
      {isLandingMode && (
        <MemoryConsentBanner
          hasConsent={memoryConsent}
          onConsentChange={(granted) => setMemoryConsent(granted)}
          isIncognito={isIncognito}
          isAuthenticated={hasAuthenticatedSession}
        />
      )}


      {/* Messages Area — this is the scroll container */}
      <div
        ref={scrollContainerRef}
        onScroll={handleScroll}
        style={{ paddingBottom: `${composerReservePx}px` }}
        className={`min-h-0 flex-1 overflow-y-auto momentum-scroll scroll-stable anchor-stable tap-clean px-3 sm:px-6 lg:px-8 pt-4 sm:pt-6 pb-4 scrollbar-spiritual safe-x ${isLandingMode ? 'mb-[var(--cookie-banner-h,0px)]' : ''}`}
      >
        <div ref={innerContentRef} className="max-w-3xl mx-auto min-h-full">
          <AnimatePresence mode="wait">
            {isLandingMode ? (
              /* ── Landing State (Claude-inspired, minimal, particles) ── */
              <motion.div
                key="landing-mode"
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
                exit={{ opacity: 0, transition: { duration: 0 } }}
                className="flex flex-col items-center justify-center py-6 sm:py-12 max-w-2xl mx-auto w-full"
              >
              <div className="text-center px-4 w-full">
                {/* Sacred Gurus Avatar with Golden Aura */}
                <motion.div
                  initial={{ opacity: 0, scale: 0.9 }}
                  animate={{ opacity: 1, scale: 1 }}
                  transition={{ duration: 0.35, ease: 'easeOut' }}
                  className="mx-auto mb-4 relative flex items-center justify-center w-16 h-16 sm:w-20 sm:h-20 rounded-full overflow-hidden border-2 border-ojas/40 shadow-[0_0_28px_hsl(var(--ojas)/0.3)] ring-2 ring-ojas/20 bg-background"
                >
                  <img
                    src={gurusPhoto}
                    alt={TEACHERS_DISPLAY_NAME}
                    className="w-full h-full object-cover"
                    loading="eager"
                  />
                </motion.div>

                <motion.h2
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: 0.1 }}
                  className="text-[24px] sm:text-[30px] font-semibold text-foreground tracking-normal leading-snug text-balance"
                >
                  {buildGreeting(selected?.slug, profile.displayName ?? '', greetingContext)}
                </motion.h2>
                <motion.p
                  initial={{ opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: 0.15 }}
                  className="mt-2 text-[13px] sm:text-sm text-muted-foreground leading-relaxed max-w-sm mx-auto"
                >
                  {buildGreetingSubline(greetingContext)}
                </motion.p>
                <div className="mt-3">
                  <TeacherGuidancePanel />
                </div>

                {/* Today's Sacred Teaching Banner (if active) */}
                {dailyTeaching?.caption && !teachingBannerDismissed && (
                  <motion.div
                    initial={{ opacity: 0, y: 8 }}
                    animate={{ opacity: 1, y: 0 }}
                    transition={{ delay: 0.2 }}
                    className="mt-4 mx-auto max-w-md rounded-2xl border border-ojas/25 bg-gradient-to-r from-ojas/10 via-background to-ojas/5 p-3.5 pe-10 shadow-xs text-left flex items-start gap-3 backdrop-blur-sm relative"
                  >
                    <button
                      type="button"
                      onClick={() => {
                        dismissTeachingBanner();
                        setTeachingBannerDismissed(true);
                        inputRef.current?.focus();
                      }}
                      className="absolute top-1 end-1 inline-flex h-8 w-8 items-center justify-center rounded-full hover:bg-ojas/10 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ojas/50"
                      aria-label={t('chat.dismissBanner', 'Dismiss banner')}
                    >
                      <X className="w-3.5 h-3.5" aria-hidden="true" />
                    </button>
                    <div className="w-8 h-8 rounded-xl bg-ojas/15 border border-ojas/30 flex items-center justify-center shrink-0 mt-0.5">
                      <Sprout className="w-4 h-4 text-ojas" />
                    </div>
                    <div className="min-w-0 flex-1">
                      <span className="text-[10px] font-semibold uppercase tracking-wider text-ojas">
                        {t('chat.todaysWisdom', "Today's Sacred Wisdom")}
                      </span>
                      <p className="mt-1 text-xs text-foreground/90 font-serif italic leading-relaxed line-clamp-2">
                        &ldquo;{dailyTeaching.caption}&rdquo;
                      </p>
                    </div>
                  </motion.div>
                )}

                {/* Landing Chat Composer */}
                <div className="w-full max-w-2xl mx-auto mt-4 mb-2 px-2 sm:px-4">
                  <ChatComposer
                    inputValue={inputValue}
                    inputRef={inputRef}
                    attachedFiles={attachedFiles}
                    onAddFile={handleAddFile}
                    onRemoveFile={handleRemoveFile}
                    onInputChange={handleInputChange}
                    onPaste={handlePaste}
                    onKeyDown={handleKeyDown}
                    onSubmit={(e, text) => handleSubmit(e, text)}
                    onStop={handleStopGeneration}
                    isTyping={isTyping}
                    isStreaming={isStreaming}
                    isAwaitingSereneMind={isAwaitingSereneMind}
                    isQuotaExceeded={quotaExceeded}
                    isListening={isListening}
                    interimTranscript={interimTranscript}
                    voiceTransportMode={voiceTransportMode}
                    isHandsFreeVoice={isHandsFreeVoice}
                    currentLanguage={currentLanguage}
                    voiceEnabled={voiceEnabled}
                    ttsEnabled={ttsEnabled}
                    isSpeaking={isSpeaking}
                    inputFocused={inputFocused}
                    isLandingMode={true}
                    onVoiceToggle={handleVoiceToggle}
                    onHandsFreeVoiceToggle={handleHandsFreeVoiceToggle}
                    onOpenVoiceMode={handleOpenVoiceMode}
                    onTtsToggle={handleTtsToggle}
                    onLanguageChange={handleLanguageChange}
                    capabilities={chatCapabilities}
                    onSereneMind={() => openSereneMind()}
                    onGuidedMeditation={() => setShowGuidedMeditation(true)}
                    onFocus={() => {
                      setInputFocused(true);
                      requestAnimationFrame(() => {
                        inputRef.current?.closest('form')?.scrollIntoView?.({ block: 'nearest' });
                      });
                    }}
                    onBlur={() => setInputFocused(false)}
                    onSlashCommand={(cmd) => {
                      setInputValue('');
                      switch (cmd) {
                        case 'serene': openSereneMind(); break;
                        case 'meditate': setShowGuidedMeditation(true); break;
                        case 'retry': if (messages.length > 0) handleRegenerate(); break;
                        case 'clear': handleNewConversation(); break;
                      }
                    }}
                  />
                </div>

                {/* Compact starter actions */}
                <motion.div
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: 0.2 }}
                  className="w-full flex flex-wrap justify-center items-center gap-2 mt-5"
                >
                  {STARTER_CARDS.map((card, idx) => (
                    <motion.button
                      key={card.id}
                      type="button"
                      initial={{ opacity: 0, y: 6 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ delay: 0.25 + idx * 0.05 }}
                      onClick={() => handleSuggestionClick(t(card.promptKey))}
                      className="group flex shrink-0 items-center gap-1.5 px-3.5 py-2 min-h-[44px] sm:min-h-[36px] rounded-xl border border-hairline bg-card hover:bg-ojas/10 hover:border-ojas/40 text-xs text-muted-foreground hover:text-foreground transition-colors no-tap-highlight"
                      title={t(card.promptKey)}
                    >
                      <card.icon className="w-3.5 h-3.5 text-ojas/70 group-hover:text-ojas transition-colors flex-shrink-0" />
                      <span className="font-medium">{t(card.eyebrowKey)}</span>
                    </motion.button>
                  ))}
                </motion.div>
              </div>
            </motion.div>
          ) : (
            <motion.div
              key="chat-mode"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              transition={{ duration: 0.25 }}
            >
              <div className="pb-4">
                <MessageList
                  messages={messages}
                  streamingId={streamingMessageId}
                  streamingContent={deferredStreamingContent}
                  onRegenerate={handleRegenerate}
                  onStartNewChat={async () => {
                    if (isIncognito || currentConversation?.isTemporary) {
                      await handleNewConversation();
                      return;
                    }
                    const priorMessages = messages;
                    let continuationSummary = currentConversation?.summary?.trim() || '';
                    if (!continuationSummary && priorMessages.some((m) => m.role === 'user')) {
                      // T1-19: no client summary call; local, user-text-only fallback.
                      continuationSummary = priorMessages
                        .filter((m) => m.role === 'user')
                        .slice(-5)
                        .map((m) => m.content.trim())
                        .filter(Boolean)
                        .join('\n');
                    }
                    await handleNewConversation(continuationSummary);
                  }}
                  onEditUserMessage={undefined}
                  onSubmitEdit={handleSubmitEdit}
                  onAction={handleInlineAction}
                  onPersonalizeTeaching={
                    personalizeTeachingEnabled() && !isIncognito
                      ? handlePersonalizeTeaching
                      : undefined
                  }
                  onCitationClick={handleCitationClick}
                  scrollContainerRef={scrollContainerRef}
                />


                {chatCapabilities.comprehensionFeedback && memoryConsent === true && hasAuthenticatedSession
                  && !isIncognito && !currentConversation?.isTemporary && !isStreaming && !isTyping && feedbackEvidenceId && (
                    <ComprehensionFeedback key={latestReply.id + feedbackEvidenceId} evidenceId={feedbackEvidenceId} />
                  )}

                {/* Single authoritative thinking indicator */}
                {(thinkingVisible || isStreaming || isTyping || showInstantPill) && (
                  <div className="flex items-start gap-2">
                    {thinkingVisible && (
                      <div className="w-7 h-7 rounded-full overflow-hidden border border-ojas/30 flex items-center justify-center flex-shrink-0 mt-0.5 shadow-[0_0_12px_hsl(var(--ojas)/0.15)] ring-1 ring-ojas/20 bg-background">
                        <img
                          src={gurusPhoto}
                          alt={TEACHERS_DISPLAY_NAME}
                          className="w-full h-full object-cover animate-pulse-soft"
                        />
                      </div>
                    )}
                    <div className="flex-1 min-w-0">
                      <ThinkingPills
                        steps={pipelineSteps}
                        visible={thinkingVisible}
                        heartbeat={pipelineHeartbeat}
                        tradition={`Ekam — ${TEACHERS_DISPLAY_NAME}`}
                        searchContext={showInstantPill ? pendingQuery : undefined}
                        fallbackLabel={
                          isStreaming && streamingContent === ''
                            ? (rotatingThinkingLabel ?? t('chat.reflecting'))
                            : t('chat.thinking.analyzing')
                        }
                        teachingPreview={teachingPreview}
                      />
                    </div>
                    {(isStreaming || isTyping || showInstantPill) && (
                      <button
                        type="button"
                        onClick={handleStopGeneration}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 mt-1 rounded-full text-[12px] font-medium text-foreground/80 border border-border/60 bg-background/80 hover:bg-destructive/10 hover:border-destructive/40 hover:text-destructive transition-colors flex-shrink-0"
                        aria-label={t('chat.stopGenerating')}
                        title={t('chat.stopGenerating') + ' (Esc)'}
                      >
                        <Square className="w-3 h-3 fill-current" />
                        {t('chat.stopGenerating')}
                      </button>
                    )}
                  </div>
                )}

                {/* Scroll anchor */}
                <div ref={messagesEndRef} className="h-1" />
              </div>
            </motion.div>
          )}
        </AnimatePresence>
        </div>
      </div>

      {!isLandingMode && (
        <motion.div
          ref={composerDockRef}
          data-testid="chat-composer-dock"
          initial={{ opacity: 0, y: 16 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.25, ease: 'easeOut' }}
          className="absolute inset-x-0 bottom-0 z-30 shrink-0 w-full px-3 sm:px-6 lg:px-8 pt-3 pb-[calc(max(0.75rem,env(safe-area-inset-bottom))+var(--cookie-banner-h,0px))] bg-background/95 backdrop-blur-md border-t border-border/30 flex flex-col max-h-[calc(100dvh-8rem)] pointer-events-auto"
        >
          {/* Flex column with a viewport-derived cap: this column is
              overflow-hidden, so an uncapped healing card / quota prompt / queue
              stack on a short viewport (or with the mobile keyboard open) pushed
              the composer below the fold with no way to scroll it back. The cap
              can only ever shrink the card stack — it scrolls internally via
              min-h-0 + overflow-y-auto — while the composer stays shrink-0, so
              the prompt bar is never the part that gets clipped. 8rem covers the
              64px header plus the health banner (~44px). */}
          <div className="min-h-0 overflow-y-auto overscroll-contain scrollbar-spiritual">
            {!quotaExceeded && <QuotaCounter />}
            {quotaExceeded && (
              <QuotaAuthPrompt
                remaining={quotaMeta.remaining}
                totalLimit={quotaMeta.totalLimit}
                retryAfterSeconds={quotaMeta.retryAfterSeconds}
              />
            )}
            <QueuedMessagesTray
              queue={queuedMessages}
              onSendNow={handleSendNowQueued}
              onEdit={handleEditQueued}
              onRemove={handleRemoveQueued}
              onClearAll={handleClearAllQueued}
            />
          </div>
          <div className="shrink-0">
          <ChatComposer
            data-testid="chat-composer"
            inputValue={inputValue}
            inputRef={inputRef}
            attachedFiles={attachedFiles}
            onAddFile={handleAddFile}
            onRemoveFile={handleRemoveFile}
            onInputChange={handleInputChange}
            onPaste={handlePaste}
            onKeyDown={handleKeyDown}
            onSubmit={(e, text) => handleSubmit(e, text)}
            onStop={handleStopGeneration}
            isTyping={isTyping}
            isStreaming={isStreaming}
            isAwaitingSereneMind={isAwaitingSereneMind}
            isQuotaExceeded={quotaExceeded}
            isListening={isListening}
            interimTranscript={interimTranscript}
            voiceTransportMode={voiceTransportMode}
            isHandsFreeVoice={isHandsFreeVoice}
            currentLanguage={currentLanguage}
            voiceEnabled={voiceEnabled}
            ttsEnabled={ttsEnabled}
            isSpeaking={isSpeaking}
            inputFocused={inputFocused}
            isLandingMode={false}
            onVoiceToggle={handleVoiceToggle}
            onHandsFreeVoiceToggle={handleHandsFreeVoiceToggle}
            onOpenVoiceMode={handleOpenVoiceMode}
            onTtsToggle={handleTtsToggle}
            onLanguageChange={handleLanguageChange}
            capabilities={chatCapabilities}
            onSereneMind={() => openSereneMind()}
            onGuidedMeditation={() => setShowGuidedMeditation(true)}
            onFocus={() => setInputFocused(true)}
            onBlur={() => setInputFocused(false)}
            onSlashCommand={(cmd) => {
              setInputValue('');
              switch (cmd) {
                case 'serene': openSereneMind(); break;
                case 'meditate': setShowGuidedMeditation(true); break;
                case 'retry': if (messages.length > 0) handleRegenerate(); break;
                case 'clear': handleNewConversation(); break;
              }
            }}
          />
          </div>
        </motion.div>
      )}

      {/* Scroll-to-bottom FAB — positioned relative to the chat column.
          Only meaningful once there's an actual conversation to scroll
          through; on the empty greeting screen the stacked content
          (heading + quote + input + suggestion cards) can exceed the
          viewport height on its own, which used to trigger this FAB to
          overlap the greeting content with nothing to "jump to". */}
      <ScrollToBottomFab
        visible={showScrollFab && messages.length > 0}
        unreadCount={unreadCount}
        bottomPx={scrollFabBottomPx}
        onClick={() => scrollToBottom('smooth')}
      />

      {/* Floating indicators that appear above the scroll area */}
      <AnimatePresence>
        {isSpeaking && (
          <motion.div
            initial={{ opacity: 0, y: 10 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 10 }}
            className="absolute left-1/2 -translate-x-1/2 bottom-28 z-30 flex items-center gap-2 px-4 py-2 rounded-full bg-prana/20 border border-prana/30"
          >
            <motion.div className="flex gap-0.5">
              {[0, 1, 2, 3].map((i) => (
                <motion.div
                  key={i}
                  className="w-1 bg-prana rounded-full"
                  animate={{ height: ['8px', '16px', '8px'] }}
                  transition={{ duration: 0.5, repeat: Infinity, delay: i * 0.1 }}
                />
              ))}
            </motion.div>
            <span className="text-sm text-prana font-medium">{t('chat.speaking', 'Speaking…')}</span>
            <button
              onClick={stopSpeaking}
              className="text-xs text-prana/70 hover:text-prana underline ml-1"
            >
              {t('chat.stop', 'Stop')}
            </button>
          </motion.div>
        )}
      </AnimatePresence>

      <AnimatePresence>
        {voiceError && (
          <motion.div
            initial={{ opacity: 0, y: 10 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 10 }}
            className="absolute left-1/2 -translate-x-1/2 bottom-28 z-30 max-w-[calc(100vw-2rem)] flex items-center gap-2 px-4 py-2 rounded-full bg-destructive/10 border border-destructive/30 backdrop-blur-md"
          >
            <AlertCircle className="w-4 h-4 text-destructive" />
            <span className="text-sm text-foreground truncate">{voiceError}</span>
            <button
              onClick={clearVoiceError}
              className="ml-1 p-0.5 rounded-full hover:bg-destructive/20 text-destructive transition-colors"
              aria-label={t('chat.dismissError', 'Dismiss error')}
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </div>

    {/* Mobile Conversation Sheet */}
    <MobileConversationSheet
      isOpen={showMobileSheet}
      onClose={() => setShowMobileSheet(false)}
      onNewConversation={handleNewConversation}
      onNewIncognitoConversation={handleNewIncognitoConversation}
      onOpenSereneMind={() => openSereneMind()}
      onSelectConversation={handleSelectConversation}
      onDeleteConversation={handleDeleteConversation}
      currentConversationId={isIncognito || currentConversation?.isTemporary ? undefined : currentConversation?.id}
      historyScope={historyScope}
    />

    {/* Starter prompt mobile preview bottom-sheet */}
    <Sheet open={pendingStarterPreview !== null} onOpenChange={(open) => { if (!open) cancelStarterPreview(); }}>
      <SheetContent side="bottom" className="rounded-t-2xl">
        <SheetHeader>
          <SheetTitle>{t('common.details')}</SheetTitle>
          <SheetDescription>
            {t('chat.editingLabel')}
          </SheetDescription>
        </SheetHeader>
        <p className="text-foreground text-base leading-relaxed whitespace-pre-wrap break-words px-1 mt-2">
          {pendingStarterPreview}
        </p>
        <SheetFooter className="flex-row gap-2 mt-4 pb-[calc(0.5rem+env(safe-area-inset-bottom,0px))]">
          <Button variant="ghost" className="flex-1 min-h-[44px] rounded-xl" onClick={cancelStarterPreview}>
            {t('common.cancel', 'Cancel')}
          </Button>
          <Button className="flex-1 min-h-[44px] rounded-xl bg-ojas hover:bg-ojas-light text-primary-foreground" onClick={confirmStarterPreview}>
            <Send className="w-4 h-4 mr-2" />
            {t('common.send', 'Send')}
          </Button>
        </SheetFooter>
      </SheetContent>
    </Sheet>

    {/* Guided Meditation Full-Screen Flow */}
    <GuidedMeditationFlow
      isOpen={showGuidedMeditation}
      onClose={() => setShowGuidedMeditation(false)}
    />

    {/* Sacred Interactive Voice Mode Modal */}
    <VoiceModeModal
      isOpen={isVoiceModeOpen}
      onClose={handleCloseVoiceMode}
      state={voiceConversation.state}
      transcript={voiceConversation.transcript}
      interimTranscript={voiceConversation.interimTranscript}
      responseTranscript={voiceConversation.responseTranscript}
      currentSentence={voiceConversation.currentSentence}
      audioLevel={voiceConversation.audioLevel}
      isMuted={voiceConversation.isMuted}
      isSpeaking={voiceConversation.isSpeaking}
      error={voiceConversation.error}
      currentLanguage={voiceConversation.currentLanguage}
      currentSpeaker={voiceConversation.currentSpeaker}
      onToggleMute={voiceConversation.toggleMute}
      onInterrupt={() => {
        streamControllerRef.current?.abort();
        voiceConversation.interruptSpeaking();
      }}
      onSubmitSpeech={voiceConversation.submitCurrentSpeech}
      onLanguageChange={(lang) => {
        voiceConversation.setLanguage(lang);
        handleLanguageChange(lang);
      }}
      onSpeakerChange={(speaker) => {
        voiceConversation.setSpeaker(speaker);
        updateProfile({ speaker, preferredVoice: speaker });
      }}
      onRetry={handleOpenVoiceMode}
    />

    {/* Quick Wisdom Card — portaled to body to avoid sidebar z-index conflicts.
        Lazy-loaded (P1-AI-16); Suspense keeps the open state snappy. */}
    {showQuickWisdomCard && createPortal(
      <Suspense fallback={null}>
        <LazyWisdomCardGenerator
          isOpen={showQuickWisdomCard}
          onClose={() => setShowQuickWisdomCard(false)}
          content={
            messages.length > 0
              ? (messages.filter(m => m.role === 'guru').pop()?.content ?? '')
              : ''
          }
        />
      </Suspense>,
      document.body
    )}

    {/* Daily Teaching Modal */}
    <DailyTeaching />

    {/* Conversation-wide Sources panel (ChatGPT-style side sheet) */}
    <ConversationSourcesPanel
      isOpen={sourcesPanelOpen}
      onClose={() => { setSourcesPanelOpen(false); setSourcesFilterMessageId(null); setSelectedSourceUrl(null); }}
      messages={sourceVisibleMessages}
      onJumpToMessage={jumpToMessage}
      filterMessageId={sourcesFilterMessageId}
      selectedSourceUrl={selectedSourceUrl}
      onClearFilter={() => { setSourcesFilterMessageId(null); setSelectedSourceUrl(null); }}
    />

    {/* In-Chat Personal Memory & Knowledge Graph Settings Modal */}
    <MemorySettingsModal
      open={memorySettingsOpen}
      onOpenChange={setMemorySettingsOpen}
      hasConsent={memoryConsent}
      onConsentChange={(granted) => setMemoryConsent(granted)}
      onMemoriesErased={() => {
        setMemoryConsent(false);
      }}
    />

    {/* Personalize Teaching Onboarding / Auth Modal */}
    <PersonalizeTeachingModal
      open={showPersonalizeModal}
      onOpenChange={setShowPersonalizeModal}
      mode={personalizeModalMode}
    />

  </div>
);
};
