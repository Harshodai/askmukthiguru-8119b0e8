import React from 'react';
import { Message } from '@/lib/chatStorage';
import { ChatMessage } from './ChatMessage';
import { Skeleton } from '@/components/ui/skeleton';
import { useTranslation } from 'react-i18next';
import type { PersonalizeTeachingRef } from '@/lib/chat/personalize';

/**
 * Native CSS virtualization.
 *
 * The previous implementation attached a ResizeObserver *and* an
 * IntersectionObserver to every message — 2N observers plus N pieces of React
 * state, all of which re-rendered the list on scroll. `content-visibility:auto`
 * hands the exact same work (skip layout/paint for off-screen subtrees) to the
 * compositor for free, and `contain-intrinsic-size: auto <h>` makes the browser
 * remember the last rendered height so the scrollbar never jumps.
 *
 * The streaming message opts out: it must stay painted so autoscroll and the
 * thinking indicator keep working.
 */
const VirtualMessageWrapper = ({
  id,
  children,
  defaultHeight = 150,
  alwaysVisible = false,
}: {
  id: string;
  children: React.ReactNode;
  defaultHeight?: number;
  alwaysVisible?: boolean;
}) => (
  <div
    data-message-id={id}
    style={
      alwaysVisible
        ? undefined
        : {
            contentVisibility: 'auto',
            containIntrinsicSize: `auto ${defaultHeight}px`,
          }
    }
  >
    {children}
  </div>
);

// ── Date separator helpers ──────────────────────────────────────────
const isSameDay = (a: Date, b: Date): boolean =>
  a.getFullYear() === b.getFullYear() &&
  a.getMonth() === b.getMonth() &&
  a.getDate() === b.getDate();

const formatDateLabel = (
  date: Date,
  t: (key: string) => string,
  locale: string,
): string => {
  const now = new Date();
  if (isSameDay(date, now)) return t('common.today');
  const yesterday = new Date(now);
  yesterday.setDate(yesterday.getDate() - 1);
  if (isSameDay(date, yesterday)) return t('common.yesterday');
  return date.toLocaleDateString(locale, { month: 'short', day: 'numeric', year: 'numeric' });
};


export const MessageList = React.memo(({
  messages,
  streamingId,
  streamingContent,
  onRegenerate,
  onStartNewChat,
  onEditUserMessage,
  onSubmitEdit,
  onAction,
  onCitationClick,
  onPersonalizeTeaching,
  loading = false,
}: {
  messages: Message[];
  streamingId?: string;
  streamingContent?: string;
  onRegenerate?: () => void;
  onStartNewChat?: () => void;
  onEditUserMessage?: (message: Message) => void;
  onSubmitEdit?: (messageId: string, newContent: string) => void;
  scrollContainerRef?: React.RefObject<HTMLDivElement>;
  onAction?: (query: string) => void;
  onCitationClick?: (messageId: string, citationIndex: number) => void;
  /** Only the latest teaching can be personalized; set when flag on, signed in, not incognito. */
  onPersonalizeTeaching?: (ref: PersonalizeTeachingRef) => void;
  /** E6.3: when true and there are no messages yet, render shadcn skeletons. */
  loading?: boolean;
}) => {
  const { t, i18n } = useTranslation();

  // E6.3: skeleton placeholder during an async initial load with no messages yet.
  if (loading && messages.length === 0) {
    return (
      <div className="space-y-4 py-2" data-testid="message-list-skeleton">
        <div className="flex justify-end">
          <Skeleton className="h-10 w-[55%] rounded-2xl" />
        </div>
        <div className="flex justify-start gap-2.5">
          <Skeleton className="h-7 w-7 rounded-full flex-shrink-0" />
          <div className="space-y-2 flex-1 max-w-[80%]">
            <Skeleton className="h-3 w-[90%]" />
            <Skeleton className="h-3 w-[75%]" />
            <Skeleton className="h-3 w-[60%]" />
          </div>
        </div>
        <div className="flex justify-start gap-2.5">
          <Skeleton className="h-7 w-7 rounded-full flex-shrink-0" />
          <Skeleton className="h-3 w-[50%]" />
        </div>
      </div>
    );
  }

  // The welcome block is useful only before the first question. Once a thread
  // contains a real user turn, keeping it above every answer adds repeated
  // product copy and pushes the teaching below the fold.
  const hasUserQuestion = messages.some((message) => message.role === 'user' && message.content.trim());
  const displayMessages = hasUserQuestion
    ? messages.filter((message) => !message.isWelcome)
    : messages;

  // Find the ID of the last guru message for the regenerate button
  let lastGuruId: string | undefined;
  for (let i = displayMessages.length - 1; i >= 0; i--) {
    if (displayMessages[i].role === 'guru') { lastGuruId = displayMessages[i].id; break; }
  }

  const groups: { label: string; messages: Message[] }[] = [];
  let currentLabel = '';
  displayMessages.forEach((msg) => {
    const ts = msg.timestamp instanceof Date ? msg.timestamp : new Date(msg.timestamp);
    const label = formatDateLabel(ts, t, i18n.language);
    if (label !== currentLabel) {
      currentLabel = label;
      groups.push({ label, messages: [msg] });
    } else {
      groups[groups.length - 1].messages.push(msg);
    }
  });

  return (
    <div className="space-y-3 sm:space-y-4 scrollbar-thin scrollbar-thumb-muted-foreground/20">
      {groups.map((group) => (
        <React.Fragment key={group.label}>
          {/* Date separator: a quiet centred label. Not sticky, so it never covers a bubble. */}
          <div className="flex justify-center pt-2">
            <span className="text-[11px] font-medium tracking-wide text-muted-foreground/80 select-none">
              {group.label}
            </span>
          </div>

          {group.messages.map((message, index) => {
            let queryText = '';
            if (message.role === 'guru') {
              const flatIndex = displayMessages.findIndex((m) => m.id === message.id);
              for (let i = flatIndex - 1; i >= 0; i--) {
                if (displayMessages[i].role === 'user') {
                  queryText = displayMessages[i].content;
                  break;
                }
              }
            }
            const isStreamingMsg = message.id === streamingId;
            const isEmptyStreaming = isStreamingMsg && !(streamingContent && streamingContent.length > 0) && message.content.length === 0;
            if (isEmptyStreaming) {
              return <div key={message.id} data-message-id={message.id} className="h-0" />;
            }
            return (
              <VirtualMessageWrapper
                key={message.id}
                id={message.id}
                defaultHeight={isStreamingMsg ? 0 : message.role === 'user' ? 65 : 320}
                alwaysVisible={isStreamingMsg || index >= group.messages.length - 8 || displayMessages.length <= 15}
              >
                {/* During the entire streaming period (including before the first token arrives)
                    mark the streaming message as active so ChatMessage can render a thinking indicator. */}
                <ChatMessage
                  message={isStreamingMsg && streamingContent !== undefined ? { ...message, content: streamingContent } : message}
                  queryText={queryText}
                  index={index}
                  isStreaming={isStreamingMsg}
                  isLastGuru={message.id === lastGuruId && !streamingId}
                  onRegenerate={message.id === lastGuruId && !streamingId ? onRegenerate : undefined}
                  onEditUserMessage={message.role === 'user' ? onEditUserMessage : undefined}
                  onSubmitEdit={message.role === 'user' ? onSubmitEdit : undefined}
                  onAction={message.role === 'guru' && message.id === lastGuruId && !streamingId ? onAction : undefined}
                  onCitationClick={message.role === 'guru' ? onCitationClick : undefined}
                  onPersonalizeTeaching={message.role === 'guru' && message.id === lastGuruId && !streamingId ? onPersonalizeTeaching : undefined}

                />
              </VirtualMessageWrapper>
            );
          })}
        </React.Fragment>
      ))}
    </div>
  );
});
MessageList.displayName = 'MessageList';
