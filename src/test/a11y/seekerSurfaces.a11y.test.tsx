/**
 * FE-18 (spec 17.3): accessibility + responsive checks for the core seeker
 * surfaces. `axe-core` is already a devDependency, so we run the real engine
 * in jsdom instead of hand-rolling name/label checks. jsdom has no layout or
 * paint, so `color-contrast` and `region` are disabled (they cannot be
 * evaluated here); everything else axe checks stays on. On top of axe we
 * assert the things axe cannot know: that a streaming status is a live
 * region, that a modal moves/traps/restores focus, and that critical controls
 * stay present at 375px and desktop widths.
 */
import { act, fireEvent, render, screen } from '@testing-library/react';
import axe from 'axe-core';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AbstainHelpCard } from '@/components/chat/AbstainHelpCard';
import { ChatComposer } from '@/components/chat/ChatComposer';
import { ChatErrorBanner } from '@/components/chat/ChatErrorBanner';
import { ChatMessage } from '@/components/chat/ChatMessage';
import { CitationPanel } from '@/components/chat/CitationPanel';
import { StreamingStatusPill } from '@/components/chat/StreamingStatusPill';
import { VoiceModeModal } from '@/components/chat/VoiceModeModal';
import { CrisisLines } from '@/components/common/CrisisLines';
import { JourneyOverview } from '@/components/profile/JourneyOverview';
import { CALL_VERIFIED_CRISIS_LINES, ERROR_CARD_CRISIS_LINES } from '@/lib/crisisHelplines';
import { chatErrorBus } from '@/lib/chatErrorBus';
import type { Message } from '@/lib/chatStorage';
import AgeConfirmPage from '@/pages/AgeConfirmPage';

vi.mock('@/components/chat/LanguageSelector', async (orig) => ({
  ...(await orig<typeof import('@/components/chat/LanguageSelector')>()),
  LanguageSelector: () => <div />,
}));
vi.mock('@/components/chat/AssistantSwitcher', () => ({ AssistantSwitcher: () => <div /> }));
vi.mock('@/components/chat/SlashCommandMenu', () => ({ SlashCommandMenu: () => <div /> }));
vi.mock('@/components/common/SereneMindProvider', () => ({
  useSereneMind: () => ({ open: vi.fn() }),
}));
vi.mock('@/integrations/supabase/client', () => ({
  supabase: {
    auth: {
      getSession: vi.fn().mockResolvedValue({ data: { session: { user: { user_metadata: {} } } } }),
      updateUser: vi.fn().mockResolvedValue({ error: null }),
    },
  },
}));
vi.mock('@/hooks/useProfile', () => ({
  useProfile: () => ({ profile: { displayName: 'Seeker', avatarDataUrl: null, preferredLanguage: 'en', ttsEnabled: false } }),
}));
vi.mock('@/hooks/useNotes', () => ({ useNotes: () => ({ createNote: vi.fn() }) }));
vi.mock('@/hooks/useStudyNotebooks', () => ({
  useStudyNotebooks: () => ({
    notebooks: [], loading: false, error: null, refresh: vi.fn(), createNotebook: vi.fn(),
    deleteNotebook: vi.fn(), addItem: vi.fn(), listItems: vi.fn().mockResolvedValue([]),
  }),
}));
vi.mock('html-to-image', () => ({ toPng: vi.fn() }));

/** Run axe on a subtree; fail with a readable list of violations. */
async function expectNoAxeViolations(node: Element) {
  // heading-order is page-context and we render subtrees, so it is off here.
  // jsdom loads no Tailwind, so the composer's `hidden` file input is not
  // display:none here as it is in a browser; exclude it, not a real finding.
  const results = await axe.run({ include: [node], exclude: [['input[type="file"].hidden']] } as axe.ElementContext, {
    rules: { 'color-contrast': { enabled: false }, region: { enabled: false }, 'heading-order': { enabled: false } },
  });
  const summary = results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(' | ')}`);
  expect(summary.join('\n')).toBe('');
}

function setViewport(width: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: width });
  window.matchMedia = ((query: string) => {
    const max = /max-width:\s*(\d+)px/.exec(query);
    const min = /min-width:\s*(\d+)px/.exec(query);
    const matches = (max ? width <= Number(max[1]) : true) && (min ? width >= Number(min[1]) : true);
    return {
      matches, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    } as unknown as MediaQueryList;
  }) as typeof window.matchMedia;
  window.dispatchEvent(new Event('resize'));
}

const guru = (o: Partial<Message> = {}): Message => ({
  id: 'g1', role: 'guru', content: 'Welcome to the beautiful state.', timestamp: new Date(), ...o,
});
const inRouter = (ui: React.ReactElement) => <MemoryRouter>{ui}</MemoryRouter>;

const composerProps = (): React.ComponentProps<typeof ChatComposer> => ({
  inputValue: '', inputRef: { current: null }, attachedFiles: [], onAddFile: vi.fn(), onRemoveFile: vi.fn(),
  onInputChange: vi.fn(), onKeyDown: vi.fn(), onSubmit: vi.fn(), onStop: vi.fn(),
  isTyping: false, isStreaming: false, isAwaitingSereneMind: false, isQuotaExceeded: false,
  isListening: false, isHandsFreeVoice: false, currentLanguage: 'en', voiceEnabled: false,
  ttsEnabled: false, isSpeaking: false, inputFocused: false, isLandingMode: false,
  onVoiceToggle: vi.fn(), onHandsFreeVoiceToggle: vi.fn(), onTtsToggle: vi.fn(), onLanguageChange: vi.fn(),
  capabilities: { sereneMind: false, guidedMeditation: false, textAttachments: false, voiceInput: false },
  onSereneMind: vi.fn(), onGuidedMeditation: vi.fn(), onFocus: vi.fn(), onBlur: vi.fn(), onSlashCommand: vi.fn(),
});

beforeEach(() => setViewport(1280));
afterEach(() => {
  act(() => chatErrorBus.dismiss());
});

describe('FE-18 chat page', () => {
  it.each([375, 1280])('composer: input and send are named and present at %ipx', async (w) => {
    setViewport(w);
    const { container } = render(inRouter(<ChatComposer {...composerProps()} inputValue="hello" />));
    expect(screen.getByRole('textbox')).toHaveAccessibleName();
    expect(screen.getByRole('button', { name: /send/i })).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it('streaming status is a polite live region so screen readers hear progress', async () => {
    const { container } = render(<StreamingStatusPill visible statusText="Searching the teachings" />);
    const live = container.querySelector('[aria-live="polite"], [role="status"]');
    expect(live).not.toBeNull();
    expect(live).toHaveTextContent(/searching the teachings/i);
    await expectNoAxeViolations(container);
  });

  it('guru message: "Related, not a direct answer" label is exposed as text, no axe violations', async () => {
    const { container } = render(
      inRouter(
        <ChatMessage
          message={guru({
            teachingPreview: [{ title: 'Discourse on Stillness', teacher: 'Sri Krishnaji', url: 'https://example.com/stillness', excerpt: 'Stillness is the sacred doorway.' }],
            groundingState: 'grounded',
            citationsVerified: true,
            verification: { passed: true, method: 'first_person_verbatim_clip_gate', citations_verified: true, direct: false },
          })}
        />,
      ),
    );
    expect(screen.getByText('Related, not a direct answer')).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it('error card is an assertive alert and every crisis tel: link has a name', async () => {
    const { container } = render(
      inRouter(
        <ChatMessage
          isLastGuru
          onRegenerate={vi.fn()}
          message={guru({ error: { kind: 'network', title: 'Connection lost', description: 'Check your connection.', actionLabel: 'retry', retryable: true } })}
        />,
      ),
    );
    expect(screen.getByRole('alert')).toHaveAttribute('aria-live', 'assertive');
    const tel = Array.from(container.querySelectorAll('a[href^="tel:"]'));
    expect(tel.length).toBe(ERROR_CARD_CRISIS_LINES.length);
    expect(tel.length).toBeGreaterThan(0);
    tel.forEach((a) => expect(a).toHaveAccessibleName());
    await expectNoAxeViolations(container);
  });

  it('page-level error banner announces politely and its controls are named', async () => {
    const { container } = render(inRouter(<ChatErrorBanner onRetry={vi.fn()} />));
    act(() => {
      chatErrorBus.publish({ kind: 'network', title: 'Offline', summary: 'No connection.', retryable: true });
    });
    expect(screen.getByRole('status')).toHaveAttribute('aria-live', 'polite');
    expect(screen.getByRole('button', { name: /dismiss/i })).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it('abstain help card buttons all have accessible names', async () => {
    const { container } = render(<AbstainHelpCard onAction={vi.fn()} />);
    screen.getAllByRole('button').forEach((b) => expect(b).toHaveAccessibleName());
    await expectNoAxeViolations(container);
  });

  it('CrisisLines: tel links carry a name that includes the number', async () => {
    const { container } = render(<CrisisLines lines={CALL_VERIFIED_CRISIS_LINES} />);
    container.querySelectorAll('a[href^="tel:"]').forEach((a) => {
      expect(a).toHaveAccessibleName(/call .* at /i);
    });
    await expectNoAxeViolations(container);
  });
});

describe('FE-18 sources / citation viewer', () => {
  const citations = [
    { title: 'On Inner Peace', url: 'https://example.com/a', quote: 'Peace is not the absence of noise.' },
    { title: '', url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ' },
  ] as React.ComponentProps<typeof CitationPanel>['citations'];

  it('opens as a labelled dialog, moves focus inside, Escape closes', async () => {
    const onClose = vi.fn();
    render(<CitationPanel isOpen onClose={onClose} citations={citations} />);
    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveAccessibleName();
    expect(dialog.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(document.activeElement ?? dialog, { key: 'Escape' });
    expect(onClose).toHaveBeenCalled();
    await expectNoAxeViolations(dialog);
  });

  it('every source link has a name (title or domain)', async () => {
    render(<CitationPanel isOpen onClose={vi.fn()} citations={citations} />);
    const dialog = await screen.findByRole('dialog');
    dialog.querySelectorAll('a').forEach((a) => expect(a).toHaveAccessibleName());
  });
});

describe('FE-18 profile / journey', () => {
  it('journey overview has named controls and no axe violations at 375px and desktop', async () => {
    for (const w of [375, 1280]) {
      setViewport(w);
      const { container, unmount } = render(
        inRouter(
          <JourneyOverview
            stats={{ totalSessions: 3, totalMinutes: 30, totalCycles: 5, streakDays: 2, lastSessionDate: new Date() }}
            conversations={[]}
            personalInsights={[]}
            onNavigate={vi.fn()}
            onContinueChat={vi.fn()}
            onPractice={vi.fn()}
          />,
        ),
      );
      container.querySelectorAll('button, a[href]').forEach((el) => expect(el).toHaveAccessibleName());
      expect(container.querySelector('h1,h2,h3')).not.toBeNull();
      await expectNoAxeViolations(container);
      unmount();
    }
  });
});

describe('FE-18 consent / age gate', () => {
  it('checkbox is labelled, autofocused, and the error is focused + described', async () => {
    const { container } = render(inRouter(<AgeConfirmPage />));
    const box = screen.getByRole('checkbox', { name: /18 years/i });
    expect(box).toHaveFocus();
    expect(screen.getByRole('heading', { level: 1 })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /continue/i }));
    const err = await screen.findByRole('alert');
    expect(err.closest('#age-confirm-error')).toHaveFocus();
    await expectNoAxeViolations(container);
  });
});

describe('FE-18 voice modal', () => {
  const voiceProps = (o: Partial<React.ComponentProps<typeof VoiceModeModal>> = {}): React.ComponentProps<typeof VoiceModeModal> => ({
    isOpen: true, onClose: vi.fn(), state: 'idle', transcript: '', interimTranscript: '', responseTranscript: '',
    audioLevel: 0, isMuted: false, isSpeaking: false, error: null, currentLanguage: 'en', currentSpeaker: 'shubh',
    onToggleMute: vi.fn(), onInterrupt: vi.fn(), onSubmitSpeech: vi.fn(), onLanguageChange: vi.fn(), onSpeakerChange: vi.fn(),
    ...o,
  });

  it.each([375, 1280])('is a labelled modal dialog with a reachable close control at %ipx', async (w) => {
    setViewport(w);
    const { container } = render(<VoiceModeModal {...voiceProps()} />);
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(dialog).toHaveAccessibleName();
    expect(screen.getByTestId('voice-mode-close-button')).toHaveAccessibleName();
    await expectNoAxeViolations(container);
  });

  it('moves focus in on open, traps Tab, and restores focus on close', async () => {
    const opener = document.createElement('button');
    opener.textContent = 'open voice';
    document.body.appendChild(opener);
    opener.focus();
    const { rerender } = render(<VoiceModeModal {...voiceProps()} />);
    await act(async () => { await new Promise((r) => requestAnimationFrame(() => r(null))); });
    const dialog = screen.getByRole('dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    const focusables = Array.from(dialog.querySelectorAll<HTMLElement>('button:not([disabled]), a[href]'));
    focusables[focusables.length - 1].focus();
    fireEvent.keyDown(document.activeElement as Element, { key: 'Tab' });
    expect(dialog.contains(document.activeElement)).toBe(true);

    rerender(<VoiceModeModal {...voiceProps({ isOpen: false })} />);
    expect(opener).toHaveFocus();
    opener.remove();
  });
});
