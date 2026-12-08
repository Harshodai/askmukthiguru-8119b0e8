import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { BrowserRouter } from 'react-router-dom';
import { DiscourseVideoModal, type DiscourseCitation } from '@/components/chat/CitationCard';
import { ChatMessage } from '@/components/chat/ChatMessage';
import { withYoutubeStart } from '@/lib/youtubeUrl';
import { isUnreviewedTranscript } from '@/lib/transcriptStatus';
import type { Message } from '@/lib/chatStorage';

vi.mock('@/hooks/useProfile', () => ({
  useProfile: () => ({
    profile: { displayName: 'Seeker', avatarDataUrl: null, preferredLanguage: 'en', ttsEnabled: false },
  }),
}));
vi.mock('@/lib/profileStorage', () => ({ getInitials: (n: string) => n.charAt(0).toUpperCase() }));
vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock('@/hooks/useNotes', () => ({ useNotes: () => ({ createNote: vi.fn().mockResolvedValue(null) }) }));
vi.mock('@/hooks/useStudyNotebooks', () => ({
  useStudyNotebooks: () => ({
    notebooks: [], loading: false, error: null, refresh: vi.fn(), createNotebook: vi.fn(),
    deleteNotebook: vi.fn(), addItem: vi.fn(), listItems: vi.fn().mockResolvedValue([]),
  }),
}));
vi.mock('@/lib/memoryApi', () => ({ memoryApi: { add: vi.fn() } }));
vi.mock('@/lib/aiService', () => ({ submitFeedbackToBackend: vi.fn() }));
vi.mock('html-to-image', () => ({ toPng: vi.fn(() => Promise.resolve('data:image/png;base64,abc')) }));

const YT = 'https://www.youtube.com/watch?v=gQiIwfA3mlk';

describe('YouTube clip link carries the clip start', () => {
  it('floors the start into t=<whole seconds>s', () => {
    expect(withYoutubeStart(YT, 2.25)).toBe('https://www.youtube.com/watch?v=gQiIwfA3mlk&t=2s');
  });

  it('keeps an explicit 0 start as t=0s (a real start, not a missing one)', () => {
    expect(withYoutubeStart(YT, 0)).toBe(`${YT}&t=0s`);
  });

  it('leaves the URL unchanged when the start is absent', () => {
    expect(withYoutubeStart(YT, undefined)).toBe(YT);
    expect(withYoutubeStart(YT, null)).toBe(YT);
    expect(withYoutubeStart(YT, Number.NaN)).toBe(YT);
  });

  it('leaves non-YouTube URLs unchanged', () => {
    expect(withYoutubeStart('https://example.org/a', 30)).toBe('https://example.org/a');
  });

  it('Open YouTube link in the clip dialog opens at the padded playback start', () => {
    const citation: DiscourseCitation = {
      index: 1,
      url: YT,
      startTimestamp: 2.5,
      playbackStartSeconds: 2.25,
      playbackEndSeconds: 20,
      quote: 'A verbatim line.',
    };
    render(<DiscourseVideoModal isOpen onClose={() => {}} citation={citation} />);
    const link = screen.getByRole('link', { name: /Open YouTube/i });
    expect(link.getAttribute('href')).toBe('https://www.youtube.com/watch?v=gQiIwfA3mlk&t=2s');
  });
});

describe('transcript provenance label', () => {
  it('keeps the absent-status default: the backend defaults a missing status to auto_transcript', () => {
    expect(isUnreviewedTranscript(undefined)).toBe(true);
    expect(isUnreviewedTranscript('reviewed')).toBe(false);
  });

  it('dialog shows the auto-generated label for an auto transcript and hides it when reviewed', () => {
    const base: DiscourseCitation = { index: 1, url: YT, quote: 'A verbatim line.' };
    const { rerender } = render(
      <DiscourseVideoModal isOpen onClose={() => {}} citation={{ ...base, transcriptStatus: 'auto_transcript' }} />,
    );
    expect(screen.getByTestId('auto-transcript-note')).toHaveTextContent('Auto-generated transcript, not reviewed');
    rerender(<DiscourseVideoModal isOpen onClose={() => {}} citation={{ ...base, transcriptStatus: 'reviewed' }} />);
    expect(screen.queryByTestId('auto-transcript-note')).not.toBeInTheDocument();
  });
});

describe('Safety support card only on real safety routes', () => {
  const guru = (over: Partial<Message>): Message => ({
    id: 'm1',
    role: 'guru',
    content: 'A plain answer about the teachings.',
    timestamp: new Date(),
    groundingState: 'abstained',
    ...over,
  } as Message);

  const renderMsg = (m: Message) =>
    render(<BrowserRouter><ChatMessage message={m} /></BrowserRouter>);

  it('does not show the card for an ordinary abstained answer', () => {
    renderMsg(guru({ groundingState: 'abstained' }));
    expect(screen.queryByText('Safety support')).not.toBeInTheDocument();
  });

  it('does not show the card for an off-domain decline (cricket)', () => {
    renderMsg(guru({ groundingState: 'safety_redirect', blocked: true, blockReason: 'Off-topic: off_domain' }));
    expect(screen.queryByText('Safety support')).not.toBeInTheDocument();
  });

  it('shows the card for a real safety redirect', () => {
    renderMsg(guru({ groundingState: 'safety_redirect', blocked: true, blockReason: 'crisis_preemption' }));
    expect(screen.getByText('Safety support')).toBeInTheDocument();
  });
});
