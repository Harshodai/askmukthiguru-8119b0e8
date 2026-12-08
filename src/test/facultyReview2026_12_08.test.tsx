import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { DailyTeachingCard, isShowableTeaching } from '@/components/ritual/DailyTeachingCard';

vi.mock('@/lib/chat/auth', () => ({
  getAccessToken: vi.fn().mockResolvedValue(undefined),
}));

const teachingPayload = (teaching: Record<string, unknown>) => ({
  date: '2026-12-08',
  teaching,
  streak: null,
  last_date: null,
  checked_in_today: false,
});

const mockRitual = (teaching: Record<string, unknown>) => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => teachingPayload(teaching),
    }),
  );
};

describe('practices "Today\'s teaching" attribution rule', () => {
  beforeEach(() => {
    localStorage.clear();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('treats a teacher quote without a source url as not showable', () => {
    expect(
      isShowableTeaching({
        text: 'x',
        speaker: 'Sri Preethaji',
        attribution: 'Sri Preethaji',
        source_label: '',
        url: '',
        kind: 'verbatim_quote',
      }),
    ).toBe(false);
  });

  it('treats a teacher quote with a source url and label as showable', () => {
    expect(
      isShowableTeaching({
        text: 'x',
        speaker: 'Sri Preethaji',
        attribution: 'Sri Preethaji',
        source_label: 'Talk title',
        url: 'https://www.youtube.com/watch?v=abc&t=42s',
        kind: 'verbatim_quote',
      }),
    ).toBe(true);
  });

  it('keeps practice prompts showable (they are not teacher quotes)', () => {
    expect(
      isShowableTeaching({
        text: 'Sit quietly.',
        speaker: '',
        attribution: 'AskMukthiGuru practice guide',
        source_label: 'Practice guide — Wisdom Reflection',
        url: '/practices/wisdom-reflection',
        kind: 'practice_prompt',
      }),
    ).toBe(true);
  });

  it('renders nothing for an unsourced teacher quote', async () => {
    mockRitual({
      text: 'An unsourced line',
      speaker: 'Sri Preethaji',
      attribution: 'Sri Preethaji',
      source_label: '',
      url: '',
      kind: 'verbatim_quote',
    });
    const { container } = render(
      <MemoryRouter>
        <DailyTeachingCard />
      </MemoryRouter>,
    );
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(container.textContent).toBe('');
    expect(screen.queryByText(/An unsourced line/)).toBeNull();
  });

  it('renders a source link for a sourced teacher quote', async () => {
    mockRitual({
      text: 'A sourced line',
      speaker: 'Sri Preethaji',
      attribution: 'Sri Preethaji',
      source_label: 'Talk title',
      url: 'https://www.youtube.com/watch?v=abc&t=42s',
      kind: 'verbatim_quote',
    });
    render(
      <MemoryRouter>
        <DailyTeachingCard />
      </MemoryRouter>,
    );
    const link = await screen.findByRole('link', { name: 'Talk title' });
    expect(link).toHaveAttribute('href', 'https://www.youtube.com/watch?v=abc&t=42s');
  });
});

describe('landing routes for footer About and nav Wisdom', () => {
  const appSource = readFileSync(resolve(__dirname, '../App.tsx'), 'utf8');

  it('redirects /about to the gurus section', () => {
    expect(appSource).toContain('<Route path="/about" element={<Navigate to="/#gurus" replace />} />');
  });

  it('redirects /wisdom to the wisdom section', () => {
    expect(appSource).toContain('<Route path="/wisdom" element={<Navigate to="/#wisdom" replace />} />');
  });
});
