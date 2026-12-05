import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, act, renderHook } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { I18nextProvider } from 'react-i18next';
import i18n from '@/i18n';
import { FrameBatchedStreamBuffer } from '@/lib/streaming/FrameBatchedStreamBuffer';
import {
  computeComposerReservePx,
  computeRevealAnswerScrollTop,
  computeScrollFabBottomPx,
  isScrollerNearBottom,
  MIN_COMPOSER_RESERVE_PX,
} from '@/lib/chat/scrollControl';
import { getEligibleFollowUpSuggestions } from '@/lib/chat/followUpEligibility';
import { useSidebarCollapsed } from '@/components/chat/DesktopSidebar';
import { ChatMessage } from '@/components/chat/ChatMessage';
import type { Message } from '@/lib/chatStorage';

vi.mock('@/hooks/useProfile', () => ({
  useProfile: () => ({
    profile: {
      id: 'test-id',
      displayName: 'Test Seeker',
      preferredLanguage: 'en',
      ttsEnabled: false,
      ttsRate: 1,
    },
    loading: false,
    update: vi.fn(),
  }),
}));

vi.mock('@/hooks/useTextToSpeech', () => ({
  useTextToSpeech: () => ({
    speak: vi.fn(),
    stop: vi.fn(),
    isSpeaking: false,
    isSupported: false,
    currentWordIndex: -1,
  }),
}));

vi.mock('@/hooks/useNotes', () => ({
  useNotes: () => ({
    notes: [],
    addNote: vi.fn(),
    removeNote: vi.fn(),
  }),
}));

vi.mock('@/components/common/SereneMindProvider', () => ({
  useSereneMind: () => ({ open: vi.fn() }),
}));

const makeGuruMessage = (overrides: Partial<Message> = {}): Message => ({
  id: 'guru-1',
  role: 'guru',
  content: 'Notice the stillness between two thoughts.',
  timestamp: new Date('2026-12-05T10:00:00Z'),
  groundingState: 'grounded',
  ...overrides,
});

describe('FrameBatchedStreamBuffer', () => {
  it('batches rapid chunks into one animation frame without synthetic typewriter pacing', () => {
    const queued: Array<() => void> = [];
    const onFlush = vi.fn();
    let nextId = 10;

    const buffer = new FrameBatchedStreamBuffer({
      onFlush,
      scheduleFrame: (cb) => {
        queued.push(cb);
        return ++nextId;
      },
      cancelFrame: vi.fn(),
    });

    buffer.push('First clause. ');
    buffer.push('Second clause! ');
    buffer.push('Third clause.');

    expect(queued).toHaveLength(1);
    expect(onFlush).not.toHaveBeenCalled();

    queued[0]();

    expect(onFlush).toHaveBeenCalledTimes(1);
    expect(onFlush).toHaveBeenCalledWith('First clause. Second clause! Third clause.');
    expect(buffer.isPending()).toBe(false);
  });

  it('cancels pending frame updates when stopped or unmounted', () => {
    const cancelFrame = vi.fn();
    const onFlush = vi.fn();
    let frameCallback: (() => void) | undefined;

    const buffer = new FrameBatchedStreamBuffer({
      onFlush,
      scheduleFrame: (cb) => {
        frameCallback = cb;
        return 42;
      },
      cancelFrame,
    });

    buffer.push('Partial output before stop');
    expect(buffer.isPending()).toBe(true);

    buffer.cancel();

    expect(cancelFrame).toHaveBeenCalledWith(42);
    expect(buffer.isPending()).toBe(false);
    expect(buffer.isCancelled()).toBe(true);

    // Late frame callback must not flush after cancel, nor accept late chunks
    frameCallback?.();
    buffer.push('Late chunk');
    expect(onFlush).not.toHaveBeenCalled();
  });

  it('flushes exact authoritative text immediately and drops queued partial frame', () => {
    const cancelFrame = vi.fn();
    const onFlush = vi.fn();
    const buffer = new FrameBatchedStreamBuffer({
      onFlush,
      scheduleFrame: () => 99,
      cancelFrame,
    });

    buffer.push('Streamed draft');
    const result = buffer.flushFinal('Authoritative normalized final text');

    expect(cancelFrame).toHaveBeenCalledWith(99);
    expect(result).toBe('Authoritative normalized final text');
    expect(onFlush).toHaveBeenCalledWith('Authoritative normalized final text');
  });
});

describe('scrollControl pure helpers', () => {
  it('computes dynamic composer reserve height and FAB offset from measured dock', () => {
    expect(computeComposerReservePx(0)).toBe(MIN_COMPOSER_RESERVE_PX);
    expect(computeComposerReservePx(120)).toBe(MIN_COMPOSER_RESERVE_PX);
    expect(computeComposerReservePx(212)).toBe(228);
    expect(computeScrollFabBottomPx(212)).toBe(224);
  });

  it('reveals a newly arrived answer start when below viewport without jumping to bottom', () => {
    const nextTop = computeRevealAnswerScrollTop(
      { top: 100, height: 600 },
      { top: 750, height: 1200 },
      400,
      2000,
    );
    expect(nextTop).toBe(1030);
  });

  it('returns null when answer top is already in comfortable viewport zone', () => {
    const nextTop = computeRevealAnswerScrollTop(
      { top: 100, height: 600 },
      { top: 180, height: 950 },
      400,
      2000,
    );
    expect(nextTop).toBeNull();
  });

  it('detects when long growing answers extend past bottom threshold', () => {
    expect(isScrollerNearBottom({ scrollTop: 900, scrollHeight: 1550, clientHeight: 600 }, 120)).toBe(true);
    expect(isScrollerNearBottom({ scrollTop: 200, scrollHeight: 1550, clientHeight: 600 }, 120)).toBe(false);
  });
});

describe('DesktopSidebar responsive tablet collapse default', () => {
  const originalWidth = window.innerWidth;

  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: originalWidth });
    localStorage.clear();
  });

  it('collapses below desktop width (772px tablet) and expands at desktop width (1280px) when unset', () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 772 });
    const tabletHook = renderHook(() => useSidebarCollapsed());
    expect(tabletHook.result.current.isCollapsed).toBe(true);

    // Explicit toggle persists preference
    act(() => {
      tabletHook.result.current.toggle();
    });
    expect(tabletHook.result.current.isCollapsed).toBe(false);
    expect(localStorage.getItem('askmukthiguru_sidebar_collapsed')).toBe('false');

    // Clear saved preference -> 1280px desktop defaults expanded
    localStorage.clear();
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1280 });
    const desktopHook = renderHook(() => useSidebarCollapsed());
    expect(desktopHook.result.current.isCollapsed).toBe(false);

    // Resizing down without saved preference collapses cleanly
    act(() => {
      Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 772 });
      window.dispatchEvent(new Event('resize'));
    });
    expect(desktopHook.result.current.isCollapsed).toBe(true);
  });
});

describe('Follow-up eligibility and ChatMessage transparency rendering', () => {
  const renderMsg = (message: Message, isStreaming = false) =>
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ChatMessage
            message={message}
            isLastGuru
            isStreaming={isStreaming}
            onAction={vi.fn()}
            onRegenerate={vi.fn()}
            onPersonalizeTeaching={vi.fn()}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );

  it('never invents generic follow-up buttons when followUpSuggestions is empty', () => {
    const msg = makeGuruMessage({ followUpSuggestions: [] });
    expect(getEligibleFollowUpSuggestions(msg, false)).toEqual([]);

    renderMsg(msg);
    expect(screen.queryByTestId('follow-up-suggestions')).toBeNull();
    expect(screen.queryByText(/Help me understand this more deeply/i)).toBeNull();
    expect(screen.queryByText(/How can I practise this today/i)).toBeNull();
  });

  it('suppresses follow-ups on welcome, error, crisis, stopped, abstention, and unavailable responses', () => {
    const ineligible: Message[] = [
      makeGuruMessage({ isWelcome: true, followUpSuggestions: ['Tell me more'] }),
      makeGuruMessage({
        content: '',
        groundingState: 'system_error',
        followUpSuggestions: ['Retry prompt'],
        error: { kind: 'server_error', title: 'Error', description: 'Please retry.', retryable: true, actionLabel: 'retry' },
      }),
      makeGuruMessage({
        content: '🆘 Please call 988 or emergency services right now.',
        groundingState: 'safety_redirect',
        blocked: true,
        followUpSuggestions: ['What else?'],
      }),
      makeGuruMessage({
        content: 'Partial answer\n\n_Stopped by you._',
        followUpSuggestions: ['Continue?'],
      }),
      makeGuruMessage({
        content: "I don't have a verified verbatim teaching that directly answers this right now.",
        groundingState: 'abstained',
        isFirstPersonAbstain: true,
        followUpSuggestions: ['Ask differently'],
      }),
      makeGuruMessage({
        content: 'Teaching check could not run.',
        groundingState: 'system_error',
        verification: { method: 'first_person_store_unavailable' },
        followUpSuggestions: ['Suggested follow-up'],
      }),
    ];

    for (const candidate of ineligible) {
      expect(getEligibleFollowUpSuggestions(candidate, false)).toEqual([]);
    }
  });

  it('renders contextual follow-ups for eligible completed grounded answers and keeps Personalize & attribution distinct', () => {
    const eligibleMsg = makeGuruMessage({
      content: 'Awareness is untouched by passing weather.',
      followUpSuggestions: ['How do I notice reactivity without judgment?'],
      personalizationProvenance: {
        used: true,
        profile_preferences: true,
        personal_memory: true,
        private_graph_links: 2,
      },
      citations: [
        {
          source: 'Sri Preethaji',
          speaker: 'Sri Preethaji',
          speakerVerified: true,
          rightsCleared: true,
          isVerbatim: true,
          url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=45s',
          quote: 'Observe the inner state without naming it.',
          textSnippet: 'Observe the inner state without naming it.',
          timestampSeconds: 45,
        },
      ],
    });

    renderMsg(eligibleMsg);

    expect(screen.getByTestId('follow-up-suggestions')).toHaveTextContent(
      'How do I notice reactivity without judgment?',
    );
    expect(screen.getByTestId('guru-teaching-card')).toHaveTextContent('Observe the inner state without naming it.');
    expect(screen.getByTestId('personalization-provenance')).toHaveTextContent(
      /Assistant-authored guidance shaped by your saved choices/i,
    );
    expect(screen.getByTestId('personalize-teaching')).toBeInTheDocument();
  });
});
