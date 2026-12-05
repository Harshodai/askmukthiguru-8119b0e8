import { useTranslation } from 'react-i18next';
import { useState, useEffect, useCallback, useRef } from 'react';
import { motion } from 'framer-motion';
import {
  Plus, Flame, MessageCircle, Trash2, Edit2, Search, X,
  BookOpen, Brain, Compass, HardDrive, EyeOff, PanelLeft, PanelLeftClose
} from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { buildChatOwnedPath } from '@/lib/workspaceNavigation';
import gurusPhoto from '@/assets/gurus-photo.jpg';
import { MeditationStats } from './MeditationStats';
import { UserMenu } from '@/components/common/UserMenu';
import {
  Conversation, loadConversations, deleteConversation,
  renameConversation
} from '@/lib/chatStorage';
import type { ChatHistoryScope } from '@/lib/chatHistoryScope';
import { groupConversations } from '@/lib/conversationGrouping';
import { memoryApi } from '@/lib/memoryApi';

const SIDEBAR_PREF_KEY = 'askmukthiguru_sidebar_collapsed';
const COLLAPSED_WIDTH = 56;
const EXPANDED_WIDTH = 280;
export const DESKTOP_SIDEBAR_BREAKPOINT_PX = 1024;

export const readDefaultSidebarCollapsed = (): boolean => {
  if (typeof window === 'undefined') return false;
  return window.innerWidth < DESKTOP_SIDEBAR_BREAKPOINT_PX;
};

interface DesktopSidebarProps {
  onNewConversation: () => void;
  onNewIncognitoConversation?: () => void;
  onOpenSereneMind: () => void;
  onSelectConversation?: (conversation: Conversation) => void;
  currentConversationId?: string;
  isCollapsed: boolean;
  onToggleCollapse: () => void;
  onDeleteConversation?: (id: string) => void;
  historyScope?: ChatHistoryScope | null;
}

export const DesktopSidebar = ({
  onNewConversation,
  onNewIncognitoConversation,
  onOpenSereneMind,
  onSelectConversation,
  currentConversationId,
  isCollapsed,
  onToggleCollapse,
  onDeleteConversation,
  historyScope,
}: DesktopSidebarProps) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [search, setSearch] = useState('');
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editValue, setEditValue] = useState('');
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [memoryCount, setMemoryCount] = useState<number>(0);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const shouldFocusSearchRef = useRef(false);

  useEffect(() => {
    let disposed = false;
    memoryApi.list(1, 1).then(res => {
      if (!disposed && res && typeof res.total === 'number') setMemoryCount(res.total);
    }).catch(() => {});
    return () => { disposed = true; };
  }, []);

  const reload = useCallback(async () => {
    setConversations(await loadConversations(historyScope));
  }, [historyScope]);

  useEffect(() => {
    reload();
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        void reload();
      }
    };
    window.addEventListener('storage', reload);
    window.addEventListener('conversation:updated', reload);
    window.addEventListener('focus', reload);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      window.removeEventListener('storage', reload);
      window.removeEventListener('conversation:updated', reload);
      window.removeEventListener('focus', reload);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [reload]);

  useEffect(() => {
    if (!isCollapsed && shouldFocusSearchRef.current) {
      shouldFocusSearchRef.current = false;
      requestAnimationFrame(() => {
        searchInputRef.current?.focus();
      });
    }
  }, [isCollapsed]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'b') {
        e.preventDefault();
        onToggleCollapse();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onToggleCollapse]);

  const handleDelete = async (id: string, e: React.MouseEvent) => {
    e.stopPropagation();
    await deleteConversation(id, historyScope);
    reload();
  };

  const handleRename = (conv: Conversation, e: React.MouseEvent) => {
    e.stopPropagation();
    setEditingId(conv.id);
    setEditValue(conv.preview || t('desktopSidebar.newConversation'));
  };

  const commitRename = async (id: string) => {
    if (editValue.trim()) {
      await renameConversation(id, editValue.trim(), historyScope);
      reload();
    }
    setEditingId(null);
  };

  // Single source of truth for secondary destinations — collapsed rail renders
  // them as icons, expanded sidebar as rows in the always-visible explore strip.
  const exploreItems = [
    { id: 'serene', icon: Flame, label: t('meditation.sereneMind'), onClick: onOpenSereneMind, title: t('desktopSidebar.sereneMindTooltip'), tour: 'meditation' },
    { id: 'practices', icon: Compass, label: t('nav.practices'), onClick: () => navigate(buildChatOwnedPath('/practices', { conversationId: currentConversationId })), title: t('nav.practices') },
    { id: 'notebooks', icon: BookOpen, label: t('nav.notebooks'), onClick: () => navigate(buildChatOwnedPath('/notebooks', { conversationId: currentConversationId })), title: t('nav.notebooks'), tour: 'notebook' },
    { id: 'second-brain', icon: HardDrive, label: t('nav.secondBrain', 'My Reflections'), onClick: () => navigate(buildChatOwnedPath('/second-brain', { conversationId: currentConversationId })), title: t('nav.secondBrain', 'My Reflections') },
    { id: 'incognito', icon: EyeOff, label: t('desktopSidebar.newIncognitoChat'), onClick: onNewIncognitoConversation, title: t('desktopSidebar.incognitoTooltip'), accent: 'amber' as const },
  ] satisfies ReadonlyArray<{
    id: string;
    icon: typeof Flame;
    label: string;
    onClick?: () => void;
    title: string;
    tour?: string;
    accent?: 'amber';
  }>;

  const filtered = search
    ? conversations.filter((conversation) => {
        const term = search.toLowerCase().trim();
        if (!term) return true;
        return (
          conversation.preview.toLowerCase().includes(term) ||
          conversation.messages.some((message) => message.content.toLowerCase().includes(term))
        );
      })
    : conversations;

  const groups = groupConversations(filtered);

  return (
    <motion.aside
      id="sidebar-panel"
      className="hidden sm:flex flex-col h-full border-r border-hairline bg-card/40 backdrop-blur-sm overflow-hidden flex-shrink-0 safe-top"
      animate={{ width: isCollapsed ? COLLAPSED_WIDTH : EXPANDED_WIDTH }}
      transition={{ duration: 0.25, ease: [0.4, 0, 0.2, 1] }}
    >
      {isCollapsed ? (
        <div className="w-[56px] flex-shrink-0 flex flex-col items-center gap-2 py-3 flex-1 min-h-0">
          <button
            type="button"
            data-testid="sidebar-toggle"
            onClick={onToggleCollapse}
            aria-controls="sidebar-panel"
            aria-expanded={false}
            aria-label={t('chat.openSidebar', 'Open sidebar')}
            title={t('desktopSidebar.expandTooltip', 'Expand sidebar (⌘B)')}
            className="group relative w-9 h-9 rounded-xl flex items-center justify-center hover:bg-ojas/10 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ojas mb-1"
          >
            <div className="w-8 h-8 rounded-full overflow-hidden ring-1 ring-ojas/20 transition-opacity duration-150 group-hover:opacity-0 group-focus-visible:opacity-0">
              <img src={gurusPhoto} alt={t('desktopSidebar.gurusAlt')} className="w-full h-full object-cover" />
            </div>
            <PanelLeft
              className="w-4 h-4 text-ojas absolute inset-0 m-auto opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-visible:opacity-100"
              aria-hidden="true"
            />
          </button>

          <button
            type="button"
            onClick={() => { void onNewConversation(); }}
            title={t('desktopSidebar.newConvTooltip')}
            aria-label={t('nav.newChat') || t('desktopSidebar.newConvTooltip') || "Start new conversation"}
            className="w-9 h-9 rounded-xl flex items-center justify-center hover:bg-ojas/10 text-muted-foreground hover:text-ojas transition-all"
          >
            <Plus className="w-4 h-4" />
          </button>

          <button
            type="button"
            onClick={() => {
              shouldFocusSearchRef.current = true;
              onToggleCollapse();
            }}
            title={t('desktopSidebar.searchPlaceholder')}
            aria-label={t('desktopSidebar.searchPlaceholder')}
            className="w-9 h-9 rounded-xl flex items-center justify-center hover:bg-ojas/10 text-muted-foreground hover:text-ojas transition-all"
          >
            <Search className="w-4 h-4" />
          </button>

          {exploreItems.map(({ id, icon: Icon, onClick, title, tour, accent }) => (
            <button
              key={id}
              type="button"
              onClick={onClick}
              title={title}
              aria-label={title}
              data-tour={tour}
              className={`w-9 h-9 rounded-xl flex items-center justify-center text-muted-foreground transition-all ${
                accent === 'amber' ? 'hover:bg-amber-950/10 hover:text-amber-600' : 'hover:bg-ojas/10 hover:text-ojas'
              }`}
            >
              <Icon className="w-4 h-4" />
            </button>
          ))}

          {conversations.length > 0 && (
            <button
              type="button"
              onClick={onToggleCollapse}
              title={`${t('chat.recentConversations', 'Recent conversations')} (${conversations.length})`}
              aria-label={t('chat.recentConversations', 'Recent conversations')}
              data-testid="collapsed-recent-chats"
              className="relative w-9 h-9 rounded-xl flex items-center justify-center hover:bg-ojas/10 text-muted-foreground hover:text-ojas transition-all mt-0.5"
            >
              <MessageCircle className="w-4 h-4" />
              <span className="absolute -top-0.5 -right-0.5 min-w-[14px] h-[14px] px-0.5 rounded-full bg-ojas/15 text-ojas-ink dark:text-ojas text-[9px] font-semibold flex items-center justify-center tabular-nums">
                {conversations.length > 9 ? '9+' : conversations.length}
              </span>
            </button>
          )}

          <div className="flex-1" />

          <div className="w-full border-t border-border/30 pt-2 flex flex-col items-center gap-1.5 px-1">
            <button
              type="button"
              onClick={() => navigate(buildChatOwnedPath('/profile', { tab: 'memory', conversationId: currentConversationId }))}
              aria-label={t('desktopSidebar.openMemories', 'Open memories')}
              title={t('desktopSidebar.openMemories', 'Open memories')}
              className="w-9 h-9 rounded-xl flex items-center justify-center hover:bg-muted/50 text-muted-foreground hover:text-foreground transition-colors"
            >
              <Brain className="w-4 h-4" />
            </button>
            <div data-tour="profile">
              <UserMenu />
            </div>
          </div>
        </div>
      ) : (
        <div className="w-[280px] flex-shrink-0 flex flex-col h-full min-w-0 relative">
          {/* Header */}
          <div className="flex items-center gap-2.5 px-3 py-3 border-b border-hairline">
            <div className="w-8 h-8 rounded-full overflow-hidden ring-1 ring-ojas/20 flex-shrink-0">
              <img src={gurusPhoto} alt={t('desktopSidebar.gurusAlt')} className="w-full h-full object-cover" />
            </div>
            <div className="flex-1 min-w-0">
              <p className="text-sm font-semibold text-foreground truncate">{t('nav.appName') === 'nav.appName' ? 'AskMukthiGuru' : t('nav.appName')}</p>
              <p className="text-[10px] text-muted-foreground">{t('desktopSidebar.tagline')}</p>
            </div>
            <button
              type="button"
              data-testid="sidebar-toggle"
              onClick={onToggleCollapse}
              aria-controls="sidebar-panel"
              aria-expanded={true}
              aria-label={t('chat.closeSidebar', 'Close sidebar')}
              title={t('desktopSidebar.collapseTooltip', 'Collapse sidebar (⌘B)')}
              className="w-8 h-8 rounded-lg flex items-center justify-center text-muted-foreground hover:text-foreground hover:bg-muted/70 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ojas flex-shrink-0"
            >
              <PanelLeftClose className="w-4 h-4" />
            </button>
          </div>

          {/* New Conversation */}
          <div className="px-2 pt-2.5 pb-2">
            <button
              onClick={() => { void onNewConversation(); }}
              className="w-full flex items-center gap-2.5 h-10 px-3 rounded-xl text-sm font-medium bg-ojas/[0.08] hover:bg-ojas/[0.14] text-foreground border border-hairline hover:border-ojas/25 transition-all"
            >
              <Plus className="w-4 h-4 flex-shrink-0" />
              {t('desktopSidebar.newConversation') === 'desktopSidebar.newConversation' ? 'New Conversation' : t('desktopSidebar.newConversation')}
            </button>
          </div>

          {/* Search */}
          <div className="px-2 pb-2">
            <div className="relative">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-muted-foreground pointer-events-none" />
              <input
                ref={searchInputRef}
                type="text"
                aria-label={t('desktopSidebar.searchPlaceholder')}
                placeholder={t('desktopSidebar.searchPlaceholder')}
                value={search}
                onChange={e => setSearch(e.target.value)}
                className="w-full h-10 pl-9 pr-9 rounded-xl bg-muted/50 border border-border/40 text-sm text-foreground placeholder:text-muted-foreground/70 outline-none transition-colors focus:bg-muted focus:border-ojas/40"
              />
              {search && (
                <button
                  onClick={() => setSearch('')}
                  aria-label={t('common.clear', 'Clear')}
                  className="absolute right-2 top-1/2 -translate-y-1/2 p-1 rounded-md hover:bg-muted"
                >
                  <X className="w-3.5 h-3.5 text-muted-foreground" />
                </button>
              )}
            </div>
          </div>

          {/* Conversation list — scrollable middle */}
          <div className="flex-1 overflow-y-auto scrollbar-spiritual px-1.5 pb-2">
            {groups.length === 0 ? (
              <div className="flex flex-col items-center justify-center py-10 gap-2">
                <BookOpen className="w-6 h-6 text-muted-foreground/60" />
                <p className="text-sm text-muted-foreground text-center whitespace-pre-line">
                  {search ? t('desktopSidebar.noResults') : t('desktopSidebar.noConversations')}
                </p>
              </div>
            ) : (
              groups.map(group => (
                <div key={group.label} className="mb-3">
                  <p className="px-2.5 pb-1 pt-2 text-[11px] font-medium tracking-wide text-muted-foreground select-none">
                    {group.label}
                  </p>
                  <div className="space-y-px">
                    {group.conversations.map(conv => (
                      <div
                        key={conv.id}
                        data-testid="conversation-item"
                        onClick={() => onSelectConversation?.(conv)}
                        className={`group flex items-center gap-2.5 px-2.5 py-2 rounded-lg cursor-pointer transition-colors ${
                          conv.id === currentConversationId
                            ? 'bg-ojas/[0.14] text-foreground font-medium'
                            : 'hover:bg-muted/60 text-foreground/80 hover:text-foreground'
                        }`}
                      >
                        <MessageCircle className={`w-4 h-4 flex-shrink-0 ${conv.id === currentConversationId ? 'text-foreground' : 'opacity-50'}`} />
                        <div className="flex-1 min-w-0">
                          {editingId === conv.id ? (
                            <input
                              autoFocus
                              value={editValue}
                              onChange={e => setEditValue(e.target.value)}
                              onBlur={() => commitRename(conv.id)}
                              onKeyDown={e => {
                                if (e.key === 'Enter') commitRename(conv.id);
                                if (e.key === 'Escape') setEditingId(null);
                              }}
                              onClick={e => e.stopPropagation()}
                              className="w-full bg-transparent text-sm outline-none border-b border-ojas/40 py-0.5"
                            />
                          ) : (
                            <p className="text-sm leading-5 truncate">
                              {conv.preview || t('desktopSidebar.newConversation')}
                            </p>
                          )}
                        </div>
                        <div className="flex items-center gap-0.5 opacity-0 group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
                          <button
                            onClick={e => handleRename(conv, e)}
                            className="flex h-6 w-6 items-center justify-center rounded hover:bg-muted/80 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1"
                            title={t('desktopSidebar.rename')}
                            aria-label={t('desktopSidebar.renameConv') === 'desktopSidebar.renameConv' ? 'Rename conversation' : t('desktopSidebar.renameConv')}
                          >
                            <Edit2 className="w-3.5 h-3.5" />
                          </button>
                          <button
                            onClick={e => {
                              e.stopPropagation();
                              setDeleteConfirmId(conv.id);
                            }}
                            className="flex h-6 w-6 items-center justify-center rounded hover:bg-destructive/15 text-muted-foreground hover:text-destructive focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1"
                            title={t('common.delete')}
                            aria-label={t('desktopSidebar.deleteConv') === 'desktopSidebar.deleteConv' ? 'Delete conversation' : t('desktopSidebar.deleteConv')}
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))
            )}
          </div>

          {/* ── Explore — always visible, no collapsible ── */}
          <div className="border-t border-hairline px-2 py-1.5">
            <p className="px-1 pb-1 pt-0.5 text-[10px] font-semibold tracking-widest text-muted-foreground uppercase select-none">
              {t('desktopSidebar.explore', 'Explore')}
            </p>
            <div className="space-y-px">
              {exploreItems.map(({ id, icon: Icon, label, onClick, title, tour, accent }) => (
                <button
                  key={id}
                  onClick={onClick}
                  title={title}
                  data-tour={tour}
                  className={`w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded-lg text-sm text-muted-foreground transition-colors ${
                    accent === 'amber' ? 'hover:bg-amber-950/10 hover:text-amber-600' : 'hover:bg-ojas/10 hover:text-ojas'
                  }`}
                >
                  <Icon className="w-4 h-4 flex-shrink-0" />
                  {label}
                </button>
              ))}
            </div>
            <div className="pt-1.5">
              <MeditationStats compact />
            </div>
          </div>

          {/* Footer: UserMenu + memories */}
          <div className="border-t border-border/30 px-2 py-1.5 flex items-center gap-1.5">
            <div data-tour="profile">
              <UserMenu />
            </div>
            <button
              type="button"
              onClick={() => navigate(buildChatOwnedPath('/profile', { tab: 'memory', conversationId: currentConversationId }))}
              aria-label={t('desktopSidebar.openMemories', 'Open memories')}
              title={t('desktopSidebar.openMemories', 'Open memories')}
              className="flex items-center gap-1.5 px-2 py-1 rounded-md hover:bg-muted/50 text-muted-foreground hover:text-foreground transition-all text-[11px]"
            >
              <Brain className="w-3 h-3" />
              <span>{t('desktopSidebar.memories', { count: memoryCount })}</span>
            </button>
          </div>

          {/* Delete confirmation overlay */}
          {deleteConfirmId && (
            <div className="absolute inset-0 bg-background/80 backdrop-blur-sm z-50 flex flex-col items-center justify-center p-4 text-center">
              <div className="bg-card border border-border/50 rounded-2xl p-4 shadow-xl max-w-[240px] space-y-3">
                <p className="text-xs font-semibold text-foreground">{t('desktopSidebar.deleteTitle') === 'desktopSidebar.deleteTitle' ? 'Delete conversation?' : t('desktopSidebar.deleteTitle')}</p>
                <p className="text-[10px] text-muted-foreground">{t('desktopSidebar.deleteWarning')}</p>
                <div className="flex items-center gap-2 justify-center">
                  <button
                    onClick={(e) => {
                      e.stopPropagation();
                      setDeleteConfirmId(null);
                    }}
                    data-testid="delete-cancel"
                    className="px-2.5 py-1.5 rounded-lg text-[10px] font-medium bg-muted hover:bg-muted/80 text-muted-foreground transition-colors"
                  >
                    {t('common.cancel')}
                  </button>
                  <button
                    onClick={async (e) => {
                      e.stopPropagation();
                      if (onDeleteConversation) {
                        onDeleteConversation(deleteConfirmId);
                      } else {
                        await deleteConversation(deleteConfirmId, historyScope);
                        reload();
                      }
                      setDeleteConfirmId(null);
                    }}
                    data-testid="delete-confirm"
                    className="px-2.5 py-1.5 rounded-lg text-[10px] font-medium bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors shadow-sm"
                  >
                    {t('common.delete')}
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>
      )}
    </motion.aside>
  );
};

export const useSidebarCollapsed = () => {
  const [hasExplicitPreference, setHasExplicitPreference] = useState<boolean>(() => {
    try {
      return localStorage.getItem(SIDEBAR_PREF_KEY) !== null;
    } catch {
      return false;
    }
  });

  const [isCollapsed, setIsCollapsed] = useState<boolean>(() => {
    try {
      const saved = localStorage.getItem(SIDEBAR_PREF_KEY);
      if (saved === 'true' || saved === 'false') return saved === 'true';
      return readDefaultSidebarCollapsed();
    } catch {
      return true;
    }
  });

  useEffect(() => {
    if (hasExplicitPreference || typeof window === 'undefined') return;
    const handleResize = () => {
      setIsCollapsed(window.innerWidth < DESKTOP_SIDEBAR_BREAKPOINT_PX);
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, [hasExplicitPreference]);

  const toggle = useCallback(() => {
    setHasExplicitPreference(true);
    setIsCollapsed(v => {
      const next = !v;
      try {
        localStorage.setItem(SIDEBAR_PREF_KEY, JSON.stringify(next));
      } catch {
        /* local storage persistence is optional */
      }
      return next;
    });
  }, []);

  return { isCollapsed, toggle };
};
