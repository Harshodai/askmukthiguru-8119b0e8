import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

// Live 2026-11-19: the owner (active consent in the DB) saw "Memory Paused" on
// every page load until the consent check returned. Unknown must not read as paused.
vi.mock('@/hooks/useChatCapabilities', () => ({ useChatCapabilities: () => ({ capabilities: null }) }));

import { ChatHeader } from '@/components/chat/ChatHeader';

const renderHeader = (memoryActive: boolean | null) =>
  render(
    <MemoryRouter>
      <ChatHeader isPersonalized memoryActive={memoryActive} onOpenMemorySettings={vi.fn()} onClearChat={vi.fn()} />
    </MemoryRouter>,
  );

describe('ChatHeader memory badge', () => {
  it('shows no badge while consent is unknown', () => {
    renderHeader(null);
    expect(screen.queryByTestId('personalization-badge')).toBeNull();
  });

  it('shows Paused only when consent is known to be off and stays visible on mobile', () => {
    renderHeader(false);
    const badge = screen.getByTestId('personalization-badge');
    expect(badge.className).not.toContain('hidden sm:inline-flex');
    expect(badge.className).toContain('inline-flex');
    expect(badge.textContent).toContain('Paused');
    expect(badge.textContent).toContain('Memory Paused');
  });

  it('shows Active when consent is granted and stays visible on mobile', () => {
    renderHeader(true);
    const badge = screen.getByTestId('personalization-badge');
    expect(badge.className).not.toContain('hidden sm:inline-flex');
    expect(badge.className).toContain('inline-flex');
    expect(badge.textContent).toContain('Active');
    expect(badge.textContent).toContain('Memory Active');
  });
});
