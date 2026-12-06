import { describe, it, expect, vi } from 'vitest';
import { createElement } from 'react';
import { render, screen } from '@testing-library/react';
import { BrowserRouter } from 'react-router-dom';
import {
  EPISTEMIC_CATEGORIES,
  formatRecoveryStrategyLabel,
  getEpistemicLabelMeta,
  normalizeEpistemicCategory,
  resolveComprehensionRecovery,
  resolveMessageEpistemicCategory,
} from '@/lib/chat/epistemicLabels';
import { ChatMessage } from '@/components/chat/ChatMessage';
import { captureChatHistoryScope } from '@/lib/chatHistoryScope';
import { normalizeCitations } from '@/lib/chat/types';
import { loadChatHistory, saveChatHistory, type Message } from '@/lib/chatStorage';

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

describe('epistemicLabels helper', () => {
  it('normalizes and resolves label metadata for all 7 canonical categories', () => {
    for (const cat of EPISTEMIC_CATEGORIES) {
      expect(normalizeEpistemicCategory(`  ${cat.toUpperCase()} `)).toBe(cat);
      const meta = getEpistemicLabelMeta(cat);
      expect(meta).not.toBeNull();
      expect(meta?.category).toBe(cat);
      expect(meta?.label.length).toBeGreaterThan(0);
      expect(meta?.isVerbatim).toBe(cat === 'verbatim_evidence' || cat === 'verified_correction');
    }
    expect(normalizeEpistemicCategory('unknown_cat')).toBeNull();
    expect(getEpistemicLabelMeta(undefined)).toBeNull();
  });

  it('resolves epistemic category from camelCase, snake_case, and verification metadata', () => {
    expect(resolveMessageEpistemicCategory({ epistemicCategory: 'verbatim_evidence' })).toBe('verbatim_evidence');
    expect(resolveMessageEpistemicCategory({ epistemic_category: 'synthesis' })).toBe('synthesis');
    expect(resolveMessageEpistemicCategory({ verification: { epistemic_category: 'paraphrase' } })).toBe('paraphrase');
    expect(resolveMessageEpistemicCategory({ epistemicCategory: 'invalid' })).toBeNull();
    expect(resolveMessageEpistemicCategory(null)).toBeNull();
  });

  it('resolves comprehension recovery metadata and formats recovery strategies', () => {
    expect(resolveComprehensionRecovery({ comprehensionRecovery: { active: false } })).toBeNull();
    const resolved = resolveComprehensionRecovery({
      comprehension_recovery: {
        active: true,
        strategy_used: 'teacher_parable',
        concept: 'awareness',
        excluded_prior_evidence_ids: ['ev-1', ''],
        feedback_prompt: 'Did this make it clearer?',
      },
    });
    expect(resolved).toEqual({
      active: true,
      strategy_used: 'teacher_parable',
      concept: 'awareness',
      excluded_prior_evidence_ids: ['ev-1'],
      feedback_prompt: 'Did this make it clearer?',
    });
    expect(formatRecoveryStrategyLabel('teacher_parable')).toBe('Teacher story & parable');
    expect(formatRecoveryStrategyLabel('simpler_language')).toBe('Simpler framing');
    expect(formatRecoveryStrategyLabel('step_by_step')).toBe('Step-by-step explanation');
    expect(formatRecoveryStrategyLabel('contrastive')).toBe('Contrastive perspective');
    expect(formatRecoveryStrategyLabel('')).toBeNull();
  });
});

describe('ChatMessage epistemic & comprehension recovery rendering', () => {
  it('renders epistemic category badge and comprehension recovery banner when provided', () => {
    const message = {
      id: 'guru-ep-1',
      role: 'guru',
      content: 'Awareness without division dissolves conflict.',
      timestamp: new Date(),
      epistemic_category: 'verbatim_evidence',
      comprehension_recovery: {
        active: true,
        strategy_used: 'simpler_language',
        concept: 'awareness',
        excluded_prior_evidence_ids: ['ev-prior-1'],
        feedback_prompt: 'Did this alternative perspective make the idea clearer?',
      },
    } as unknown as Message;

    render(
      createElement(
        BrowserRouter,
        null,
        createElement(ChatMessage, { message }),
      ),
    );

    const badge = screen.getByTestId('epistemic-category-badge');
    expect(badge).toHaveTextContent('Verbatim teacher words');
    expect(badge).toHaveAttribute('data-epistemic-category', 'verbatim_evidence');

    const banner = screen.getByTestId('comprehension-recovery-banner');
    expect(banner).toHaveTextContent('Simpler framing');
    expect(banner).toHaveTextContent('awareness');
    expect(banner).toHaveTextContent('Did this alternative perspective make the idea clearer?');
  });

  it('preserves epistemic_category on normalizeCitations and MessageSchema reload persistence', async () => {
    const normalized = normalizeCitations([
      {
        url: 'https://www.youtube.com/watch?v=abcdefghijk',
        title: 'Stillness Talk',
        epistemic_category: 'verbatim_evidence',
      },
    ]);
    expect(normalized[0]?.epistemicCategory).toBe('verbatim_evidence');

    localStorage.clear();
    await captureChatHistoryScope();
    saveChatHistory([
      {
        id: 'm1',
        role: 'guru',
        content: 'Peace begins in observation.',
        timestamp: new Date('2026-12-05T00:00:00Z'),
        epistemicCategory: 'synthesis',
        comprehensionRecovery: {
          active: true,
          strategy_used: 'step_by_step',
          concept: 'observation',
          excluded_prior_evidence_ids: ['ev-1'],
          feedback_prompt: 'Did this step-by-step view help?',
        },
      },
    ]);
    const reloaded = loadChatHistory();
    expect(reloaded[0]?.epistemicCategory).toBe('synthesis');
    expect(reloaded[0]?.comprehensionRecovery?.strategy_used).toBe('step_by_step');
    expect(reloaded[0]?.comprehensionRecovery?.excluded_prior_evidence_ids).toEqual(['ev-1']);
  });
});
