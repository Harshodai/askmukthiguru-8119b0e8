import { describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { ConversationSourcesPanel, sourceIdentity } from '@/components/chat/ConversationSourcesPanel';
import { resolveDisplayCitations, structuredDisplayCitations } from '@/lib/chat/displayCitations';
import { injectCitationLinks } from '@/components/chat/ChatMessage';

vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));

describe('conversation source navigation', () => {
  it('filters unsafe links and focuses the selected deduplicated timestamped source', async () => {
    const target = 'https://example.com/video?t=20s';
    render(<ConversationSourcesPanel isOpen onClose={vi.fn()} onJumpToMessage={vi.fn()}
      filterMessageId="a" selectedSourceUrl={sourceIdentity({ url: 'https://example.com/video', playbackUrl: target })} messages={[
        { id: 'a', role: 'guru', citations: [
          { url: 'https://example.com/first', title: 'First' },
          { url: 'https://example.com/video', playbackUrl: target, title: 'Selected' },
          { url: 'javascript:alert(1)', title: 'Unsafe' },
          { url: 'not a URL', title: 'Malformed' },
        ] },
        { id: 'b', role: 'guru', citations: [{ url: 'https://example.com/video', playbackUrl: target, title: 'Selected' }] },
      ]} />);
    const selected = screen.getByText('Selected').closest('a');
    expect(selected).toHaveAttribute('href', target);
    expect(screen.queryByText('Unsafe')).not.toBeInTheDocument();
    expect(screen.queryByText('Malformed')).not.toBeInTheDocument();
    expect(screen.getAllByText('Selected')).toHaveLength(1);
    await waitFor(() => expect(selected).toHaveFocus());
  });

  it('uses displayed citation ordering and recovers legacy inline links', () => {
    const base = { role: 'guru', content: 'See https://example.com/inline', groundingState: 'grounded' };
    expect(resolveDisplayCitations({ ...base, citations: [{ url: 'javascript:bad' }, { url: 'https://example.com/good' }] }).visibleCitations[0].url).toBe('https://example.com/good');
    expect(resolveDisplayCitations(base).visibleCitations[0].url).toBe('https://example.com/inline');
    expect(structuredDisplayCitations(base)).toEqual([]);
    expect(resolveDisplayCitations({ ...base, groundingState: 'abstained' }).visibleCitations).toEqual([]);
    const original = [{ url: 'javascript:bad' }, { url: 'https://example.com/good' }];
    const visible = resolveDisplayCitations({ ...base, citations: original }).visibleCitations;
    expect(injectCitationLinks('First [1], second [2]', visible, original)).toBe('First [1], second [[2]](#cite-1-2)');
    expect(resolveDisplayCitations({ ...base, citations: [
      { url: '/api/media/videos/../../bad' }, { url: 'video:no-playback' },
      { url: 'video:bad-playback', playbackUrl: 5 as unknown as string },
      { url: '/api/media/videos/good' },
    ] }).visibleCitations.map((c) => c.url)).toEqual(['/api/media/videos/good']);
  });

  it('preserves local media and distinguishes canonical sources with shared playback', () => {
    const playback = 'https://example.com/play';
    render(<ConversationSourcesPanel isOpen onClose={vi.fn()} onJumpToMessage={vi.fn()} messages={[
      { id: 'a', role: 'guru', citations: [
        { url: '/api/media/videos/abc', title: 'Local' },
        { url: 'video:one', playbackUrl: playback, title: 'First source' },
        { url: 'video:two', playbackUrl: playback, title: 'Second source' },
        { url: 'video:unsafe', playbackUrl: 'javascript:bad', title: 'Unsafe video' },
      ] },
    ]} />);
    expect(screen.getByText('Local').closest('a')).toHaveAttribute('href', '/api/media/videos/abc');
    expect(screen.getByText('First source').closest('a')).toHaveAttribute('href', playback);
    expect(screen.getByText('Second source').closest('a')).toHaveAttribute('href', playback);
    expect(screen.queryByText('Unsafe video')).not.toBeInTheDocument();
  });
});
