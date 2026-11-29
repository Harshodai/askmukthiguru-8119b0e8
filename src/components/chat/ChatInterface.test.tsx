import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { BrowserRouter } from 'react-router-dom';
import { ChatInterface } from './ChatInterface';

// Mock all necessary hooks and components
vi.mock('@/hooks/useProfile', () => ({
  useProfile: () => ({
    profile: {
      id: 'test-id',
      displayName: 'Test User',
      preferredLanguage: 'en',
      ttsEnabled: false,
      ttsRate: 1,
      prePracticeLog: undefined,
    },
  }),
}));

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    user: { id: 'test-id', email: 'test@example.com' },
  }),
}));

vi.mock('@/integrations/supabase/client', () => ({
  supabase: { auth: { getSession: vi.fn().mockResolvedValue({ data: { session: null } }) } },
}));

vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({
    toast: vi.fn(),
  }),
}));

vi.mock('@/components/common/SereneMindProvider', () => ({
  useSereneMind: () => ({
    open: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSpeechRecognition', () => ({
  useSpeechRecognition: () => ({
    transcript: '',
    interimTranscript: '',
    isListening: false,
    isSupported: true,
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
    isSupported: true,
  }),
}));

let msgIdCounter = 0;
vi.mock('@/lib/chatStorage', () => ({
  setIncognitoMode: vi.fn(),
  generateId: () => `test-msg-id-${++msgIdCounter}`,
  saveConversation: vi.fn(),
  loadConversation: vi.fn().mockReturnValue(null),
  loadConversations: vi.fn().mockReturnValue([]),
  createNewConversation: vi.fn().mockReturnValue({
    id: 'test-conv-id',
    messages: [],
    updatedAt: new Date(),
    preview: '',
  }),
  getConversationPreview: vi.fn().mockReturnValue('preview'),
  getCurrentConversationId: vi.fn().mockReturnValue(null),
  setCurrentConversationId: vi.fn(),
}));

// Mock the AI service
vi.mock('@/lib/aiService', () => ({
  sendMessage: vi.fn().mockResolvedValue({ content: 'Mocked guru response', citations: [] }),
  sendMessageStreaming: vi.fn().mockImplementation(() => ({
    [Symbol.asyncIterator]: async function* () {
      yield { type: 'message', text: 'Mocked guru response' };
    }
  })),
  generateConversationTitle: vi.fn().mockResolvedValue('Finding Peace'),
  queueMemoryExtraction: vi.fn().mockResolvedValue(undefined),
  setLanguage: vi.fn(),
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

vi.mock('@/components/chat/DesktopSidebar', () => ({
  DesktopSidebar: () => <div data-testid="desktop-sidebar">Sidebar</div>,
  useSidebarCollapsed: () => ({
    isCollapsed: false,
    toggle: vi.fn(),
  }),
}));

vi.mock('@/components/chat/ChatHeader', () => ({
  ChatHeader: () => <div data-testid="chat-header">Header</div>,
}));

vi.mock('@/hooks/useDailyTeaching', () => ({
  useDailyTeaching: () => ({ teaching: null, loading: false, error: null, refetch: vi.fn() }),
}));
vi.mock('./HealingPathCard', () => ({
  HealingPathCard: () => <div data-testid="healing-path-card" />,
}));
vi.mock('./MemoryConsentBanner', () => ({
  MemoryConsentBanner: () => <div data-testid="memory-consent-banner" />,
}));
vi.mock('@/components/meditation/GuidedMeditationFlow', () => ({
  GuidedMeditationFlow: () => null,
}));

vi.mock('./ChatComposer', () => ({
  ChatComposer: ({ inputValue, onInputChange, onSubmit, isStreaming, isTyping, 'data-testid': dataTestId }: {
    inputValue: string;
    onInputChange: (event: { target: { value: string } }) => void;
    onSubmit: (event: { preventDefault: () => void }, text?: string) => void;
    isStreaming?: boolean;
    isTyping?: boolean;
    'data-testid'?: string;
  }) => (
    <div data-testid={dataTestId}>
      <textarea aria-label="Your message" value={inputValue} onChange={onInputChange} />
      <button
        aria-label={isStreaming || isTyping ? 'Queue message' : 'Send message'}
        type="button"
        onClick={() => onSubmit({ preventDefault: () => {} }, inputValue)}
      >
        {isStreaming || isTyping ? 'Queue' : 'Send'}
      </button>
    </div>
  ),
}));

vi.mock('./DailyTeaching', () => ({
  DailyTeaching: () => null,
}));

vi.mock('@/components/chat/MessageList', () => ({
  MessageList: ({ messages = [] }: { messages?: Array<{ role: string; content: string }> }) => (
    <div data-testid="message-list">
      {messages.map((m, idx) => (
        <div key={idx} data-testid={`message-bubble-${m.role}`}>
          {m.content}
        </div>
      ))}
    </div>
  ),
}));

import { fireEvent, waitFor } from '@testing-library/react';
import { sendMessage, sendMessageStreaming } from '@/lib/aiService';
import { loadConversations, setCurrentConversationId } from '@/lib/chatStorage';

describe('ChatInterface', () => {
  beforeEach(() => {
    // We need browser layout shims that remain constructible after other tests.
    class TestResizeObserver {
      observe = vi.fn();
      unobserve = vi.fn();
      disconnect = vi.fn();
    }
    vi.stubGlobal('ResizeObserver', TestResizeObserver);
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    vi.clearAllMocks();
  });

  it('renders without crashing and displays the sidebar', () => {
    render(
      <BrowserRouter>
        <ChatInterface />
      </BrowserRouter>
    );

    expect(screen.getByTestId('desktop-sidebar')).toBeInTheDocument();
    expect(screen.getByTestId('chat-header')).toBeInTheDocument();
  });

  it('allows user to type and send a message', async () => {
    render(
      <BrowserRouter>
        <ChatInterface />
      </BrowserRouter>
    );

    await waitFor(() => {
      expect(setCurrentConversationId).toHaveBeenCalledWith('test-conv-id', expect.objectContaining({ key: 'guest' }));
    });
    const input = await screen.findByLabelText('Your message');

    fireEvent.change(input, { target: { value: 'How do I find peace?' } });
    await waitFor(() => {
      expect(input).toHaveValue('How do I find peace?');
    });
    fireEvent.click(screen.getByLabelText('Send message'));

    await waitFor(() => {
      expect(sendMessageStreaming).toHaveBeenCalledWith(
        expect.any(Array),
        'How do I find peace?',
        0,
        undefined,
        'test-conv-id',
        null,
        undefined,
        false,
        expect.any(AbortSignal),
        undefined,
        undefined,
        expect.objectContaining({
          mode: 'balanced_guidance',
          includePractice: true,
          includeReflection: true,
          actionDepth: 'one_step',
        }),
        undefined,
        'en',
        undefined,
        undefined,
        expect.objectContaining({ key: 'guest' }),
      );
    });

    expect(screen.queryByTestId('memory-consent-banner')).not.toBeInTheDocument();

    // Check if the mock message appears in the list
  });

  it('keeps the composer visible when an existing conversation is loaded', async () => {
    vi.mocked(loadConversations).mockResolvedValueOnce([{
      id: 'populated-conv-id',
      startedAt: new Date(),
      updatedAt: new Date(),
      preview: 'A prior question',
      messageCount: 2,
      messages: [
        { id: 'prior-user', role: 'user', content: 'A prior question', timestamp: new Date() },
        { id: 'prior-guru', role: 'guru', content: 'A prior answer', timestamp: new Date() },
      ],
    }]);

    render(
      <BrowserRouter>
        <ChatInterface />
      </BrowserRouter>,
    );

    expect(await screen.findByText('A prior answer')).toBeInTheDocument();
    expect(await screen.findByTestId('chat-composer-dock')).toBeInTheDocument();
    expect(screen.getByTestId('chat-composer')).toBeInTheDocument();
    expect(await screen.findByLabelText('Your message')).toBeInTheDocument();
    expect(screen.getByLabelText('Send message')).toBeInTheDocument();
  });

  it('renders only one response bubble for streaming blocked response', async () => {
    vi.mocked(sendMessageStreaming).mockImplementation(() => ({
      [Symbol.asyncIterator]: async function* () {
        yield { type: 'token', text: 'Content was blocked by safety policy' };
        yield {
          type: 'done',
          blocked: true,
          blockReason: 'generic_guardrail',
          intent: 'QUERY',
          citations: [],
          meditationStep: 0,
          followUpSuggestions: [],
        };
      },
    } as any));

    render(
      <BrowserRouter>
        <ChatInterface />
      </BrowserRouter>
    );

    await waitFor(() => {
      expect(setCurrentConversationId).toHaveBeenCalledWith('test-conv-id', expect.objectContaining({ key: 'guest' }));
    });

    const input = await screen.findByLabelText('Your message');
    fireEvent.change(input, { target: { value: 'test blocked query' } });
    await waitFor(() => {
      expect(input).toHaveValue('test blocked query');
    });
    fireEvent.click(await screen.findByLabelText('Send message'));

    await waitFor(() => {
      const guruBubbles = screen.getAllByTestId('message-bubble-guru');
      // 1 initial welcome message + 1 response message = 2 guru bubbles (was 3 before duplicate fix)
      expect(guruBubbles).toHaveLength(2);
      expect(guruBubbles[1]).toHaveTextContent('Content was blocked by safety policy');
    });
  });

  it('persists streamed teachingPreview on final message commit without closure race', async () => {
    const teachingItem = {
      title: 'Discourse on Witnessing',
      teacher: 'Sri Preethaji',
      url: 'https://example.com/witnessing',
      excerpt: 'Be with what is.',
    };

    vi.mocked(sendMessageStreaming).mockImplementation(() => ({
      [Symbol.asyncIterator]: async function* () {
        yield { type: 'teaching_preview', items: [teachingItem] };
        yield { type: 'token', text: 'Peace arises in witnessing.' };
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

    render(
      <BrowserRouter>
        <ChatInterface />
      </BrowserRouter>
    );

    await waitFor(() => {
      expect(setCurrentConversationId).toHaveBeenCalledWith('test-conv-id', expect.objectContaining({ key: 'guest' }));
    });

    const input = await screen.findByLabelText('Your message');
    fireEvent.change(input, { target: { value: 'tell me about witnessing' } });
    fireEvent.click(await screen.findByLabelText('Send message'));

    await waitFor(() => {
      const guruBubbles = screen.getAllByTestId('message-bubble-guru');
      expect(guruBubbles).toHaveLength(2);
      expect(guruBubbles[1]).toHaveTextContent('Peace arises in witnessing.');
    });
  });

  it('queues multiple follow-up questions while streaming and drains them sequentially', async () => {
    let callCount = 0;
    let resolveStream1!: () => void;
    const stream1Promise = new Promise<void>((resolve) => {
      resolveStream1 = resolve;
    });

    vi.mocked(sendMessageStreaming).mockImplementation((_history, text) => {
      callCount++;
      const currentCall = callCount;
      return {
        [Symbol.asyncIterator]: async function* () {
          yield { type: 'token', text: `Response ${currentCall} for ${text}` };
          if (currentCall === 1) {
            await stream1Promise;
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
      } as any;
    });

    render(
      <BrowserRouter>
        <ChatInterface />
      </BrowserRouter>
    );

    await waitFor(() => {
      expect(setCurrentConversationId).toHaveBeenCalledWith('test-conv-id', expect.objectContaining({ key: 'guest' }));
    });

    const input = await screen.findByLabelText('Your message');

    // 1. Send first message
    const landingInput = await screen.findByLabelText('Your message');
    fireEvent.change(landingInput, { target: { value: 'Question 1' } });
    fireEvent.click(await screen.findByLabelText('Send message'));

    // Wait until stream 1 is active (stop button is present)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /stop generating/i })).toBeInTheDocument();
    });

    // 2. Queue second message while stream 1 is generating (using active sticky composer textarea)
    const activeInput = await screen.findByLabelText('Your message');
    fireEvent.change(activeInput, { target: { value: 'Question 2' } });
    const queueBtn1 = await screen.findByRole('button', { name: /queue message/i });
    fireEvent.click(queueBtn1);

    // Verify QueuedMessagesTray appears with Question 2
    await waitFor(() => {
      expect(screen.getByText('Question 2')).toBeInTheDocument();
    });

    // 3. Queue third message while stream 1 is still generating
    fireEvent.change(activeInput, { target: { value: 'Question 3' } });
    const queueBtn2 = await screen.findByRole('button', { name: /queue message/i });
    fireEvent.click(queueBtn2);

    // Verify QueuedMessagesTray updates to contain both queued items
    await waitFor(() => {
      expect(screen.getByText('Question 2')).toBeInTheDocument();
      expect(screen.getByText('Question 3')).toBeInTheDocument();
    });

    // 4. Resolve stream 1 and verify that stream 1 completes and auto-drains Question 2 and Question 3
    resolveStream1();

    await waitFor(
      () => {
        expect(callCount).toBe(3);
      },
      { timeout: 4000 }
    );
  });
});
