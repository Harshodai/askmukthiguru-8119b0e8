import { useState } from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CitationBadge, DiscourseVideoModal } from '@/components/chat/CitationCard';
import { focusCitationInspectorTrigger, LinkSearchModal } from '@/components/chat/LinkSearchModal';
import type { Citation } from '@/lib/chat/types';

const CITATION = {
  index: 1,
  url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
  title: 'On Stillness',
};

const VideoDialogWithOpener = () => {
  const [activeCitation, setActiveCitation] = useState<typeof CITATION | null>(null);
  return (
    <>
      <CitationBadge
        citation={CITATION}
        onOpenVideoModal={(citation) => setActiveCitation(citation as typeof CITATION)}
      />
      <DiscourseVideoModal
        isOpen={!!activeCitation}
        onClose={() => setActiveCitation(null)}
        citation={activeCitation}
      />
    </>
  );
};

const InspectorToVideoJourney = () => {
  const [inspectedCitation, setInspectedCitation] = useState<typeof CITATION | null>(null);
  const [activeVideoCitation, setActiveVideoCitation] = useState<typeof CITATION | null>(null);

  const playFromInspector = (citation: Citation) => {
    // Mirrors ChatMessage's transition: the inspector closes before video opens,
    // so restore to the persistent citation control rather than the removed
    // inspector Play Video button.
    const messageRoot = document.querySelector<HTMLElement>('[data-message-id="message-1"]');
    const trigger = messageRoot && inspectedCitation
      ? focusCitationInspectorTrigger(messageRoot, 1, inspectedCitation.title)
      : null;
    if (!trigger) messageRoot?.focus({ preventScroll: true });
    setInspectedCitation(null);
    setActiveVideoCitation(citation as typeof CITATION);
  };

  return (
    <div data-message-id="message-1" tabIndex={-1}>
      <CitationBadge
        citation={CITATION}
        onOpenVideoModal={() => setActiveVideoCitation(CITATION)}
        onInspectPassage={(citation) => setInspectedCitation(citation as typeof CITATION)}
      />
      <LinkSearchModal
        isOpen={!!inspectedCitation}
        onClose={() => setInspectedCitation(null)}
        citation={inspectedCitation}
        onPlayVideo={playFromInspector}
      />
      <DiscourseVideoModal
        isOpen={!!activeVideoCitation}
        onClose={() => setActiveVideoCitation(null)}
        citation={activeVideoCitation}
      />
    </div>
  );
};

describe('teaching video dialog keyboard access', () => {
  afterEach(() => vi.unstubAllGlobals());
  it('keeps initial focus outside the cross-origin player, closes with Escape, and restores focus', async () => {
    render(<VideoDialogWithOpener />);
    const opener = screen.getByRole('button', { name: 'Citation 1: On Stillness' });
    opener.focus();
    fireEvent.click(opener);

    const dialog = await screen.findByRole('dialog', { name: 'On Stillness' });
    await waitFor(() => expect(dialog).toHaveFocus());
    expect(document.activeElement).not.toBe(screen.getByTitle('On Stillness'));

    fireEvent.keyDown(dialog, { key: 'Escape', code: 'Escape' });

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(opener).toHaveFocus();
  });

  it('keeps an accessible close control available', async () => {
    render(<VideoDialogWithOpener />);
    fireEvent.click(screen.getByRole('button', { name: 'Citation 1: On Stillness' }));

    await screen.findByRole('dialog', { name: 'On Stillness' });
    expect(screen.getByRole('button', { name: 'Close' })).toBeInTheDocument();
  });

  it('restores focus to the pointer opener when the browser did not focus it', async () => {
    render(<VideoDialogWithOpener />);
    const opener = screen.getByRole('button', { name: 'Citation 1: On Stillness' });

    // Pointer activation on Safari can leave document.activeElement on body.
    fireEvent.pointerDown(opener, { pointerId: 1, pointerType: 'mouse', isPrimary: true });
    fireEvent.click(opener, { detail: 1 });

    const dialog = await screen.findByRole('dialog', { name: 'On Stillness' });
    await waitFor(() => expect(dialog).toHaveFocus());
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(opener).toHaveFocus();
  });

  it('keeps the cross-origin iframe out of the parent dialog tab sequence', async () => {
    render(<VideoDialogWithOpener />);
    fireEvent.click(screen.getByRole('button', { name: 'Citation 1: On Stillness' }));

    await screen.findByRole('dialog', { name: 'On Stillness' });
    expect(screen.getByTitle('On Stillness')).toHaveAttribute('tabindex', '-1');
    expect(screen.getByRole('link', { name: /open youtube/i })).toHaveAttribute('target', '_blank');
  });

  it('restores to the connected passage button after inspector-to-player transition', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }));
    render(<InspectorToVideoJourney />);
    const passageTrigger = screen.getByRole('button', { name: 'Inspect passage 1: On Stillness' });
    fireEvent.click(passageTrigger);

    const inspectorPlayButton = await screen.findByRole('button', { name: /play video/i });
    fireEvent.click(inspectorPlayButton);

    const dialog = await screen.findByRole('dialog', { name: 'On Stillness' });
    await waitFor(() => expect(dialog).toHaveFocus());
    await waitFor(() => expect(screen.queryByRole('button', { name: /play video/i })).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(document.body.contains(passageTrigger)).toBe(true);
    expect(passageTrigger).toHaveFocus();
  });
});
