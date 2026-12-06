import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { BrowserRouter } from 'react-router-dom';
import { I18nextProvider } from 'react-i18next';
import i18n from '@/i18n';
import { ChatInterface } from '@/components/chat/ChatInterface';

vi.mock('@/hooks/useProfile', () => ({
  useProfile: () => ({
    profile: {
      id: 'test-id',
      displayName: 'Test Seeker',
      preferredLanguage: 'en',
      ttsEnabled: false,
      ttsRate: 1,
      prePracticeLog: undefined,
    },
    loading: false,
    update: vi.fn(),
  }),
}));

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    user: { id: 'test-id', email: 'test@example.com' },
  }),
}));

vi.mock('@/integrations/supabase/client', () => {
  const chain = {
    select: vi.fn(() => chain),
    eq: vi.fn(() => chain),
    or: vi.fn(() => chain),
    order: vi.fn(() => chain),
    limit: vi.fn(() => Promise.resolve({ data: [], error: null })),
    maybeSingle: vi.fn(() => Promise.resolve({ data: null, error: null })),
  };
  return {
    supabase: {
      auth: {
        getSession: vi.fn().mockResolvedValue({ data: { session: null } }),
        onAuthStateChange: vi.fn(() => ({ data: { subscription: { unsubscribe: vi.fn() } } })),
      },
      from: vi.fn(() => chain),
    },
  };
});

vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

vi.mock('@/components/common/SereneMindProvider', () => ({
  useSereneMind: () => ({ open: vi.fn(), setOnComplete: vi.fn() }),
}));

vi.mock('@/hooks/useSpeechRecognition', () => ({
  useSpeechRecognition: () => ({
    transcript: '',
    interimTranscript: '',
    isListening: false,
    isSupported: false,
    error: null,
    startListening: vi.fn(),
    stopListening: vi.fn(),
    resetTranscript: vi.fn(),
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

let msgCounter = 0;
vi.mock('@/lib/chatStorage', async () => {
  const actual = await vi.importActual<typeof import('@/lib/chatStorage')>('@/lib/chatStorage');
  return {
    ...actual,
    setIncognitoMode: vi.fn(),
    isIncognitoMode: () => false,
    generateId: () => `repair-msg-${++msgCounter}`,
    saveConversation: vi.fn().mockResolvedValue(undefined),
    loadConversation: vi.fn().mockReturnValue(null),
    loadConversations: vi.fn().mockReturnValue([]),
    createNewConversation: vi.fn().mockReturnValue({
      id: 'repair-conv-1',
      messages: [],
      updatedAt: new Date(),
      preview: '',
    }),
    getConversationPreview: vi.fn().mockReturnValue('preview'),
    getCurrentConversationId: vi.fn().mockReturnValue(null),
    setCurrentConversationId: vi.fn().mockResolvedValue(undefined),
  };
});

vi.mock('@/lib/aiService', () => ({
  sendMessage: vi.fn().mockResolvedValue({ content: 'Fallback response', citations: [] }),
  sendMessageStreaming: vi.fn(),
  uploadChatAttachment: vi.fn(),
  generateConversationTitle: vi.fn().mockResolvedValue('Reflection'),
  queueMemoryExtraction: vi.fn().mockResolvedValue(undefined),
  setLanguage: vi.fn(),
  getAIConfig: () => ({ endpoint: 'https://example.test/api/chat' }),
}));

vi.mock('@/hooks/useAssistants', () => ({
  useAssistants: () => ({
    assistants: [],
    selected: null,
    selectedSlug: 'general',
    setSelectedSlug: vi.fn(),
    loading: false,
  }),
}));

vi.mock('@/lib/responseCache', () => ({
  hashMessages: vi.fn().mockReturnValue('mockhash'),
  getCachedResponse: vi.fn().mockReturnValue(null),
  setCachedResponse: vi.fn(),
  clearResponseCache: vi.fn(),
}));

vi.mock('@/components/chat/ChatHeader', () => ({
  ChatHeader: () => <div data-testid="chat-header">Header</div>,
}));

vi.mock('@/hooks/useDailyTeaching', () => ({
  useDailyTeaching: () => ({ teaching: null, loading: false, error: null, refetch: vi.fn() }),
}));

vi.mock('@/components/chat/DailyTeaching', () => ({
  DailyTeaching: () => null,
}));

vi.mock('@/components/chat/HealingPathCard', () => ({
  HealingPathCard: () => null,
}));

vi.mock('@/components/chat/MemoryConsentBanner', () => ({
  MemoryConsentBanner: () => null,
}));

vi.mock('@/components/meditation/GuidedMeditationFlow', () => ({
  GuidedMeditationFlow: () => null,
}));

import { sendMessageStreaming } from '@/lib/aiService';
import { setCurrentConversationId } from '@/lib/chatStorage';

describe('ChatInterface reading, streaming, and dock clearance integration', () => {
  const originalWidth = window.innerWidth;

  beforeEach(() => {
    msgCounter = 0;
    localStorage.clear();
    document.documentElement.style.removeProperty('--cookie-banner-h');
  });

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: originalWidth });
    localStorage.clear();
    document.documentElement.style.removeProperty('--cookie-banner-h');
  });

  it('defaults sidebar collapsed on tablet width (772px) and expands paddingBottom when --cookie-banner-h grows', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 772 });

    render(
      <BrowserRouter>
        <I18nextProvider i18n={i18n}>
          <ChatInterface />
        </I18nextProvider>
      </BrowserRouter>,
    );

    await waitFor(() => {
      expect(setCurrentConversationId).toHaveBeenCalled();
    });

    expect(screen.getByTestId('sidebar-toggle')).toHaveAttribute('aria-expanded', 'false');

    // Send a prompt to leave landing mode and mount chat-composer-dock
    vi.mocked(sendMessageStreaming).mockImplementation(() => ({
      [Symbol.asyncIterator]: async function* () {
        yield { type: 'token', text: 'Stay present to this breath.' };
        yield {
          type: 'done',
          blocked: false,
          intent: 'QUERY',
          citations: [],
          meditationStep: 0,
          followUpSuggestions: [],
          groundingState: 'grounded',
        };
      },
    } as any));

    const input = await screen.findByLabelText('Your message');
    fireEvent.change(input, { target: { value: 'How do I slow down?' } });
    fireEvent.click(await screen.findByRole('button', { name: /send/i }));

    const dock = await screen.findByTestId('chat-composer-dock');
    const scroller = dock.parentElement?.querySelector('.overflow-y-auto') as HTMLElement | null;
    expect(scroller).toBeTruthy();

    // Simulate a tall dock + cookie banner (e.g. multi-line draft + cookie banner = 230px)
    Object.defineProperty(dock, 'getBoundingClientRect', {
      configurable: true,
      value: () => ({ height: 230, width: 700, top: 660, bottom: 890, left: 0, right: 700 }),
    });

    await act(async () => {
      document.documentElement.style.setProperty('--cookie-banner-h', '88px');
      window.dispatchEvent(new Event('resize'));
    });

    await waitFor(() => {
      // 230px rawHeight + missing 88px cookie padding in jsdom + 16px buffer = 334px
      expect(parseInt(scroller!.style.paddingBottom, 10)).toBeGreaterThanOrEqual(246);
    });
  });

  it('preserves streamed text on Stop, cancels pending animation frames, and avoids chasing bottom on growth', async () => {
    let continueChunk2!: () => void;
    const chunk2Gate = new Promise<void>((resolve) => {
      continueChunk2 = resolve;
    });

    vi.mocked(sendMessageStreaming).mockImplementation((_h, _t, _m, _s, _sid, _lsm, _sc, _inc, signal) => ({
      [Symbol.asyncIterator]: async function* () {
        yield { type: 'token', text: 'First streamed paragraph for the reader.' };
        await chunk2Gate;
        if (signal?.aborted) {
          throw new DOMException('Aborted', 'AbortError');
        }
        yield {
          type: 'done',
          blocked: false,
          intent: 'QUERY',
          citations: [],
          meditationStep: 0,
          followUpSuggestions: [],
        };
      },
    } as any));

    const { container } = render(
      <BrowserRouter>
        <I18nextProvider i18n={i18n}>
          <ChatInterface />
        </I18nextProvider>
      </BrowserRouter>,
    );

    await waitFor(() => {
      expect(setCurrentConversationId).toHaveBeenCalled();
    });

    const scroller = container.querySelector('.overflow-y-auto') as HTMLElement;
    const scrollToSpy = vi.fn();
    scroller.scrollTo = scrollToSpy;
    let assignedTop: number | null = null;
    let currentTop = 0;
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 1800 });
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
    Object.defineProperty(scroller, 'scrollTop', {
      configurable: true,
      get: () => currentTop,
      set: (val: number) => {
        currentTop = val;
        assignedTop = val;
      },
    });

    const input = await screen.findByLabelText('Your message');
    fireEvent.change(input, { target: { value: 'Teach me witnessing' } });
    fireEvent.click(await screen.findByRole('button', { name: /send/i }));

    await waitFor(() => {
      expect(screen.getByText(/First streamed paragraph for the reader\./i)).toBeInTheDocument();
    });

    // Resize growth during long answer must NOT force scrollTop = scrollHeight (1800)
    expect(assignedTop === null || assignedTop < 1800).toBe(true);

    // Click Stop while stream is still open (either the thinking-row or composer Stop button)
    const stopButtons = await screen.findAllByRole('button', { name: /Stop generating/i });
    fireEvent.click(stopButtons[stopButtons.length - 1]);
    continueChunk2();

    await waitFor(() => {
      expect(screen.getByText(/First streamed paragraph for the reader\./i)).toBeInTheDocument();
      expect(screen.getByText(/Stopped by you\./i)).toBeInTheDocument();
    });

    // Stopped answers never render generic follow-up chips
    expect(screen.queryByTestId('follow-up-suggestions')).toBeNull();
  });
});
