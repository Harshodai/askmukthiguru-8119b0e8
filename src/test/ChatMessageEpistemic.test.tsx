import { describe, it, expect, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { BrowserRouter } from 'react-router-dom';
import { ChatMessage } from '@/components/chat/ChatMessage';
import type { Message } from '@/lib/chatStorage';

vi.mock('@/hooks/useProfile', () => ({
  useProfile: () => ({
    profile: { displayName: 'Seeker', avatarDataUrl: null, preferredLanguage: 'en', ttsEnabled: false },
  }),
}));

vi.mock('@/lib/profileStorage', () => ({
  getInitials: (name: string) => name.charAt(0).toUpperCase(),
}));

vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

vi.mock('@/hooks/useNotes', () => ({
  useNotes: () => ({ createNote: vi.fn().mockResolvedValue(null) }),
}));

vi.mock('@/hooks/useStudyNotebooks', () => ({
  useStudyNotebooks: () => ({
    notebooks: [],
    loading: false,
    error: null,
    refresh: vi.fn(),
    createNotebook: vi.fn(),
    deleteNotebook: vi.fn(),
    addItem: vi.fn(),
    listItems: vi.fn().mockResolvedValue([]),
  }),
}));

vi.mock('@/lib/memoryApi', () => ({
  memoryApi: { add: vi.fn() },
}));

vi.mock('@/lib/aiService', () => ({
  submitFeedbackToBackend: vi.fn(),
}));

vi.mock('@/lib/chat', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/chat')>()),
  submitFeedbackToBackend: vi.fn().mockResolvedValue(undefined),
}));

vi.mock('@/lib/chatStorage', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/chatStorage')>();
  return {
    ...actual,
    saveFeedback: vi.fn(),
  };
});

vi.mock('html-to-image', () => ({
  toPng: vi.fn(() => Promise.resolve('data:image/png;base64,abc')),
}));

vi.mock('react-i18next', async () => {
  const en = (await import('@/locales/en.json')).default as Record<string, unknown>;
  return {
    useTranslation: () => ({
      t: (key: string, optsOrFallback?: Record<string, unknown> | string) => {
        const fallback = typeof optsOrFallback === 'string' ? optsOrFallback : undefined;
        const value = key
          .split('.')
          .reduce((acc: unknown, part: string) => (acc as Record<string, unknown> | null)?.[part], en);
        return typeof value === 'string' ? value : (fallback ?? key);
      },
    }),
  };
});

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <BrowserRouter>{children}</BrowserRouter>
);

const makeGuruMessage = (overrides: Partial<Message> & Record<string, unknown> = {}): Message =>
  ({
    id: 'msg-epistemic-1',
    role: 'guru',
    content: 'Notice the quiet space between two thoughts.',
    timestamp: new Date('2026-12-05T00:00:00Z'),
    groundingState: 'grounded',
    ...overrides,
  }) as Message;

describe('ChatMessage epistemic category badge', () => {
  it.each([
    {
      category: 'verbatim_evidence',
      label: 'Verbatim teacher words',
      title: "Direct recorded words from the teacher's discourse.",
      isVerbatim: true,
    },
    {
      category: 'verified_correction',
      label: 'Verified transcript correction',
      title: 'Human-verified transcript correction anchored to the original recording.',
      isVerbatim: true,
    },
    {
      category: 'paraphrase',
      label: 'Source-grounded paraphrase',
      title: 'Restatement grounded in cited teaching sources, not a verbatim quote.',
      isVerbatim: false,
    },
    {
      category: 'synthesis',
      label: 'Multi-source synthesis',
      title: 'Synthesized across multiple cited teaching passages, not a single verbatim quote.',
      isVerbatim: false,
    },
    {
      category: 'application',
      label: 'Applied reflection',
      title: "Illustrative application or practice framing, not the teacher's own words.",
      isVerbatim: false,
    },
    {
      category: 'interpretation',
      label: 'Interpretive guidance',
      title: 'Reflective guidance based on general spiritual context, not a direct teacher quote.',
      isVerbatim: false,
    },
  ])(
    'renders epistemic-category-badge for $category with expected label and tooltip',
    ({ category, label, title, isVerbatim }) => {
      render(
        <ChatMessage
          message={makeGuruMessage({ epistemicCategory: category })}
        />,
        { wrapper },
      );

      const badge = screen.getByTestId('epistemic-category-badge');
      expect(badge).toHaveAttribute('data-epistemic-category', category);
      expect(badge).toHaveTextContent(label);
      expect(badge).toHaveAttribute('title', title);
      if (isVerbatim) {
        expect(badge.className).toContain('border-ojas/30');
      } else {
        expect(badge.className).toContain('border-border/60');
      }
    },
  );

  it('resolves epistemic category from snake_case verification metadata as well', () => {
    render(
      <ChatMessage
        message={makeGuruMessage({
          epistemicCategory: undefined,
          verification: { epistemic_category: 'synthesis' },
        })}
      />,
      { wrapper },
    );

    const badge = screen.getByTestId('epistemic-category-badge');
    expect(badge).toHaveAttribute('data-epistemic-category', 'synthesis');
    expect(badge).toHaveTextContent('Multi-source synthesis');
  });

  it('suppresses epistemic-category-badge on abstained, safety_redirect, crisis, streaming, welcome, error, or missing epistemicCategory', () => {
    const suppressedCases: Array<{ label: string; props: { message: Message; isStreaming?: boolean } }> = [
      {
        label: 'abstained first-person reply',
        props: {
          message: makeGuruMessage({
            id: 'abstain-1',
            groundingState: 'abstained',
            isFirstPersonAbstain: true,
            routeDecision: 'first_person_abstain',
            epistemicCategory: null,
            content: "I don't have a verified verbatim teaching that directly answers this.",
          }),
        },
      },
      {
        label: 'safety_redirect even when epistemicCategory is supplied',
        props: {
          message: makeGuruMessage({
            id: 'safety-1',
            groundingState: 'safety_redirect',
            epistemicCategory: 'verbatim_evidence',
            content: 'Please pause and care for yourself gently.',
          }),
        },
      },
      {
        label: 'crisis helpline response',
        props: {
          message: makeGuruMessage({
            id: 'crisis-1',
            groundingState: 'grounded',
            epistemicCategory: 'interpretation',
            content: '🆘 If you are in immediate crisis, please reach out to 988.',
          }),
        },
      },
      {
        label: 'missing epistemicCategory',
        props: {
          message: makeGuruMessage({
            id: 'missing-ep-1',
            groundingState: 'grounded',
            epistemicCategory: undefined,
          }),
        },
      },
      {
        label: 'streaming assistant turn',
        props: {
          isStreaming: true,
          message: makeGuruMessage({
            id: 'streaming-1',
            epistemicCategory: 'verbatim_evidence',
          }),
        },
      },
      {
        label: 'welcome message',
        props: {
          message: makeGuruMessage({
            id: 'welcome-1',
            isWelcome: true,
            epistemicCategory: 'interpretation',
          }),
        },
      },
      {
        label: 'assistant error message',
        props: {
          message: makeGuruMessage({
            id: 'error-1',
            epistemicCategory: 'interpretation',
            error: { kind: 'server_error', title: 'Temporary issue', description: 'Please retry.' },
          }),
        },
      },
      {
        label: 'user message',
        props: {
          message: makeGuruMessage({
            id: 'user-1',
            role: 'user',
            epistemicCategory: 'verbatim_evidence',
          }),
        },
      },
    ];

    for (const testCase of suppressedCases) {
      const { unmount } = render(<ChatMessage {...testCase.props} />, { wrapper });
      expect(
        screen.queryByTestId('epistemic-category-badge'),
        `Expected badge suppressed for ${testCase.label}`,
      ).toBeNull();
      unmount();
    }
  });
});

describe('ChatMessage comprehension recovery banner', () => {
  it.each([
    { strategy: 'teacher_parable', expectedLabel: 'Teacher story & parable' },
    { strategy: 'simpler_language', expectedLabel: 'Simpler framing' },
    { strategy: 'step_by_step', expectedLabel: 'Step-by-step explanation' },
    { strategy: 'contrastive', expectedLabel: 'Contrastive perspective' },
    { strategy: null, expectedLabel: 'Alternative explanation' },
  ])(
    'renders comprehension-recovery-banner for strategy "$strategy" with concept chip and feedback prompt',
    ({ strategy, expectedLabel }) => {
      const aiExplanation = 'Think of awareness like a mirror that reflects clouds without holding them.';
      render(
        <ChatMessage
          message={makeGuruMessage({
            epistemicCategory: 'paraphrase',
            content: aiExplanation,
            comprehensionRecovery: {
              active: true,
              strategy_used: strategy,
              concept: 'awareness',
              excluded_prior_evidence_ids: ['ev-prev-1'],
              feedback_prompt: 'Did this framing make the concept clearer?',
            },
          })}
        />,
        { wrapper },
      );

      const banner = screen.getByTestId('comprehension-recovery-banner');
      expect(banner).toHaveAttribute('aria-label', 'Alternative explanation for clarity');
      expect(within(banner).getByText(expectedLabel)).toBeInTheDocument();
      expect(within(banner).getByText('awareness')).toBeInTheDocument();
      expect(
        within(banner).getByText('Did this framing make the concept clearer?'),
      ).toBeInTheDocument();

      // Epistemic separation: AI explanation carries non-verbatim badge & never creates a verbatim teacher card
      const badge = screen.getByTestId('epistemic-category-badge');
      expect(badge).toHaveAttribute('data-epistemic-category', 'paraphrase');
      expect(badge).toHaveAttribute('title', expect.stringContaining('not a verbatim quote'));
      expect(screen.queryByTestId('guru-teaching-card')).toBeNull();
      expect(screen.getByText(aiExplanation)).toBeInTheDocument();
      expect(screen.queryByText(/Sri Preethaji|Sri Krishnaji/)).toBeNull();
    },
  );

  it('omits concept chip when concept is "unspecified" and omits banner when inactive or safety-redirected', () => {
    const first = render(
      <ChatMessage
        message={makeGuruMessage({
          id: 'recovery-unspecified-1',
          epistemicCategory: 'interpretation',
          comprehensionRecovery: {
            active: true,
            strategy_used: 'step_by_step',
            concept: 'unspecified',
            feedback_prompt: 'Was this step-by-step view helpful?',
          },
        })}
      />,
      { wrapper },
    );

    const banner = screen.getByTestId('comprehension-recovery-banner');
    expect(within(banner).getByText('Step-by-step explanation')).toBeInTheDocument();
    expect(within(banner).getByText('Was this step-by-step view helpful?')).toBeInTheDocument();
    expect(within(banner).queryByText('unspecified')).toBeNull();
    first.unmount();

    const inactive = render(
      <ChatMessage
        message={makeGuruMessage({
          id: 'recovery-inactive-2',
          epistemicCategory: 'interpretation',
          comprehensionRecovery: {
            active: false,
            strategy_used: 'step_by_step',
            concept: 'stillness',
            feedback_prompt: 'Should not render',
          },
        })}
      />,
      { wrapper },
    );
    expect(screen.queryByTestId('comprehension-recovery-banner')).toBeNull();
    inactive.unmount();

    const safety = render(
      <ChatMessage
        message={makeGuruMessage({
          id: 'recovery-safety-3',
          groundingState: 'safety_redirect',
          epistemicCategory: 'interpretation',
          comprehensionRecovery: {
            active: true,
            strategy_used: 'simpler_language',
            concept: 'stillness',
            feedback_prompt: 'Should not render on safety redirect',
          },
        })}
      />,
      { wrapper },
    );
    expect(screen.queryByTestId('comprehension-recovery-banner')).toBeNull();
    safety.unmount();
  });

  it('re-renders when epistemicCategory or comprehensionRecovery arrive post-stream on same message id', () => {
    const initialMsg = makeGuruMessage({
      id: 'memo-rerender-1',
      content: 'Streamed text.',
      epistemicCategory: null,
      comprehensionRecovery: null,
    });
    const { rerender } = render(<ChatMessage message={initialMsg} />, { wrapper });
    expect(screen.queryByTestId('epistemic-category-badge')).toBeNull();
    expect(screen.queryByTestId('comprehension-recovery-banner')).toBeNull();

    rerender(
      <ChatMessage
        message={{
          ...initialMsg,
          epistemicCategory: 'paraphrase',
          comprehensionRecovery: {
            active: true,
            strategy_used: 'simpler_language',
            concept: 'presence',
            feedback_prompt: 'Did this help clarify presence?',
          },
        }}
      />,
    );

    expect(screen.getByTestId('epistemic-category-badge')).toHaveAttribute(
      'data-epistemic-category',
      'paraphrase',
    );
    expect(screen.getByTestId('comprehension-recovery-banner')).toBeInTheDocument();
  });
});
