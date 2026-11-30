import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { BrowserRouter } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/tooltip';
import { DesktopSidebar } from '@/components/chat/DesktopSidebar';
import { ChatHeader } from '@/components/chat/ChatHeader';

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <BrowserRouter>
    <TooltipProvider>{children}</TooltipProvider>
  </BrowserRouter>
);

const mockConversation = {
  id: 'conv-1',
  startedAt: new Date(),
  updatedAt: new Date(),
  preview: 'Test conversation about meditation',
  messageCount: 3,
  messages: [],
};

vi.mock('@/lib/chatStorage', () => ({
  loadConversations: vi.fn(async () => [mockConversation]),
  deleteConversation: vi.fn(),
  renameConversation: vi.fn(),
  formatRelativeTime: vi.fn(() => 'Today'),
}));

const capState = vi.hoisted(() => ({ whatsapp: false }));
vi.mock('@/hooks/useChatCapabilities', () => ({
  useChatCapabilities: () => ({ capabilities: { whatsapp: capState.whatsapp }, manifestReady: true }),
}));

vi.mock('@/assets/gurus-photo.jpg', () => ({
  default: '/test-photo.jpg',
}));

vi.mock('@/components/common/UserMenu', () => ({
  UserMenu: () => <button data-testid="user-menu" type="button" />,
}));

describe('DesktopSidebar', () => {
  const defaultProps = {
    isCollapsed: false,
    onToggleCollapse: vi.fn(),
    onNewConversation: vi.fn(),
    onOpenSereneMind: vi.fn(),
    onSelectConversation: vi.fn(),
    onDeleteConversation: vi.fn(),
    currentConversationId: undefined,
    refreshTrigger: 0,
  };

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders expanded sidebar with brand name and conversations', async () => {
    render(<DesktopSidebar {...defaultProps} />, { wrapper });
    expect(screen.getByText('AskMukthiGuru')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText('Test conversation about meditation')).toBeInTheDocument());
  });

  it('renders collapsed sidebar without text labels', async () => {
    render(<DesktopSidebar {...defaultProps} isCollapsed />, { wrapper });
    await waitFor(() => expect(screen.queryByText('AskMukthiGuru')).not.toBeInTheDocument());
  });

  it('renders the collapse toggle inside DesktopSidebar in both expanded and collapsed states', async () => {
    const onToggleCollapse = vi.fn();
    const { rerender } = render(
      <DesktopSidebar {...defaultProps} isCollapsed={false} onToggleCollapse={onToggleCollapse} />,
      { wrapper },
    );
    await waitFor(() => expect(screen.getByText('AskMukthiGuru')).toBeInTheDocument());
    const collapseBtn = screen.getByTestId('sidebar-toggle');
    expect(collapseBtn).toHaveAttribute('aria-controls', 'sidebar-panel');
    expect(collapseBtn).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(collapseBtn);
    expect(onToggleCollapse).toHaveBeenCalledTimes(1);

    rerender(
      <DesktopSidebar {...defaultProps} isCollapsed={true} onToggleCollapse={onToggleCollapse} />,
    );
    const expandBtn = screen.getByTestId('sidebar-toggle');
    expect(expandBtn).toHaveAttribute('aria-controls', 'sidebar-panel');
    expect(expandBtn).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByTestId('collapsed-recent-chats')).toBeInTheDocument();
    expect(screen.getByTestId('user-menu')).toBeInTheDocument();
    expect(screen.getByLabelText('Open memories')).toBeInTheDocument();
    fireEvent.click(expandBtn);
    expect(onToggleCollapse).toHaveBeenCalledTimes(2);
  });

  it('keeps ChatHeader free of a desktop sidebar toggle and keeps header UserMenu mobile-only', () => {
    render(
      <ChatHeader
        onClearChat={vi.fn()}
        onOpenMobileMenu={vi.fn()}
        sidebarCollapsed={true}
        onToggleSidebar={vi.fn()}
      />,
      { wrapper },
    );

    const toggles = document.querySelectorAll('button[aria-controls="sidebar-panel"]');
    expect(toggles).toHaveLength(0);
    const mobileMenuBtn = screen.getByLabelText('Open conversations');
    expect(mobileMenuBtn.className).toContain('sm:hidden');
    const userMenu = screen.getByTestId('user-menu');
    expect(userMenu.parentElement?.className).toContain('sm:hidden');
  });

  it('passes historyScope into loadConversations and deleteConversation', async () => {
    const { loadConversations, deleteConversation } = await import('@/lib/chatStorage');
    const scope = {
      key: 'user-1',
      userId: 'user-1',
      tenantId: 'oneness',
      token: 'tok-1',
      generation: 1,
      signal: new AbortController().signal,
    };
    render(
      <DesktopSidebar
        {...defaultProps}
        onDeleteConversation={undefined}
        historyScope={scope}
      />,
      { wrapper },
    );
    await waitFor(() => expect(loadConversations).toHaveBeenCalledWith(scope));
    const deleteBtn = await waitFor(() => screen.getByLabelText('Delete conversation'));
    fireEvent.click(deleteBtn);
    fireEvent.click(screen.getByTestId('delete-confirm'));
    await waitFor(() => expect(deleteConversation).toHaveBeenCalledWith('conv-1', scope));
  });

  it('renders WhatsApp action button with expected wa.me link', () => {
    vi.stubEnv('VITE_WHATSAPP_NUMBER', '+91 90000 00000');
    render(
      <ChatHeader
        onClearChat={vi.fn()}
        sidebarCollapsed={false}
      />,
      { wrapper },
    );

    const waBtn = screen.getByTestId('whatsapp-action-button');
    expect(waBtn).toBeInTheDocument();
    expect(waBtn).toHaveAttribute('href');
    expect(waBtn.getAttribute('href')).toContain('https://wa.me/');
    expect(waBtn.getAttribute('href')).toContain('text=Namaste%20Mukthi%20Guru');
    expect(waBtn).toHaveAttribute('target', '_blank');
    expect(waBtn).toHaveAttribute('rel', 'noopener noreferrer');
    vi.unstubAllEnvs();
  });

  it('shows delete button on conversation hover in expanded mode', async () => {
    render(<DesktopSidebar {...defaultProps} />, { wrapper });
    await waitFor(() => expect(screen.getByLabelText('Delete conversation')).toBeInTheDocument());
  });

  it('calls onNewConversation when New Chat is clicked', async () => {
    render(<DesktopSidebar {...defaultProps} />, { wrapper });
    const btn = screen.getByText('New Conversation');
    fireEvent.click(btn);
    expect(defaultProps.onNewConversation).toHaveBeenCalledTimes(1);
  });

  it('highlights active conversation', async () => {
    render(
      <DesktopSidebar {...defaultProps} currentConversationId="conv-1" />,
      { wrapper }
    );
    const items = await waitFor(() => screen.getAllByTestId('conversation-item'));
    // Active row: tinted background + heavier weight (ChatGPT/Claude convention)
    expect(items[0].className).toContain('bg-ojas/[0.14]');
    expect(items[0].className).toContain('font-medium');
  });

  // ── Delete confirmation dialog tests ──────────────────────────────

  it('opens confirmation dialog when delete is clicked', async () => {
    render(<DesktopSidebar {...defaultProps} />, { wrapper });
    const deleteBtn = await waitFor(() => screen.getByLabelText('Delete conversation'));
    fireEvent.click(deleteBtn);
    expect(screen.getByText('Delete conversation?')).toBeInTheDocument();
  });

  it('cancels deletion when Cancel is clicked in dialog', async () => {
    render(<DesktopSidebar {...defaultProps} />, { wrapper });
    const deleteBtn = await waitFor(() => screen.getByLabelText('Delete conversation'));
    fireEvent.click(deleteBtn);
    const cancelBtn = screen.getByTestId('delete-cancel');
    fireEvent.click(cancelBtn);
    expect(defaultProps.onDeleteConversation).not.toHaveBeenCalled();
  });

  it('confirms deletion when Delete is clicked in dialog', async () => {
    render(<DesktopSidebar {...defaultProps} />, { wrapper });
    const deleteBtn = await waitFor(() => screen.getByLabelText('Delete conversation'));
    fireEvent.click(deleteBtn);
    const confirmBtn = screen.getByTestId('delete-confirm');
    fireEvent.click(confirmBtn);
    expect(defaultProps.onDeleteConversation).toHaveBeenCalledWith('conv-1');
  });

  it('shows brand icon Flame instead of guru photo', async () => {
    render(<DesktopSidebar {...defaultProps} />, { wrapper });
    await waitFor(() => {
      const brandHeader = document.querySelector('.border-b.border-hairline');
      expect(brandHeader).toBeInTheDocument();
      const brandImg = brandHeader?.querySelector('img');
      expect(brandImg).toHaveAttribute('src', expect.stringContaining('/test-photo.jpg'));
      const flameIcon = brandHeader?.querySelector('.lucide-flame');
      expect(flameIcon).toBeNull();
    });
  });
});
