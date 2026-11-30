import { memo, useRef, useState, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import {
  CHAT_MAX_SINGLE_ATTACHMENT_BYTES,
  formatMegabytes,
} from '@/lib/chat/attachmentLimits';
import { motion, AnimatePresence } from 'framer-motion';
import { useToast } from '@/hooks/use-toast';
import {
  Send, Square, Plus, Mic, X, FileText, AudioLines, Headphones, Volume2, VolumeX,
} from 'lucide-react';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Button } from '@/components/ui/button';
import { AssistantSwitcher } from './AssistantSwitcher';
import { SlashCommandMenu, type SlashCommandId } from './SlashCommandMenu';
import type { PromptInputMessage } from '@/components/ai-elements/prompt-input';
import {
  PromptInput,
  PromptInputFooter,
  PromptInputSubmit,
  PromptInputTextarea,
  PromptInputTools,
} from '@/components/ai-elements/prompt-input';

import { hapticAudio } from '@/lib/audio/hapticAudio';

interface ChatComposerProps {
  inputValue: string;
  inputRef: React.RefObject<HTMLTextAreaElement | null>;
  attachedFiles: { id: string; name: string; content: string }[];
  onAddFile: (file: File | { name: string; content: string }) => void | Promise<boolean>;
  onRemoveFile: (id: string) => void;
  onInputChange: (e: React.ChangeEvent<HTMLTextAreaElement>) => void;
  onPaste?: (e: React.ClipboardEvent<HTMLTextAreaElement>) => void;
  onKeyDown: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void;
  onSubmit: (e?: React.FormEvent, text?: string) => void;
  onStop: () => void;
  isTyping: boolean;
  isStreaming: boolean;
  isAwaitingSereneMind: boolean;
  isQuotaExceeded?: boolean;
  isListening: boolean;
  interimTranscript?: string;
  voiceTransportMode?: 'streaming' | 'recording';
  isHandsFreeVoice: boolean;
  currentLanguage: string;
  voiceEnabled: boolean;
  ttsEnabled: boolean;
  isSpeaking: boolean;
  inputFocused: boolean;
  isLandingMode: boolean;
  onVoiceToggle: () => void;
  onHandsFreeVoiceToggle: () => void;
  onOpenVoiceMode?: () => void;
  onTtsToggle: () => void;
  onLanguageChange: (code: string) => void;
  capabilities?: {
    sereneMind: boolean;
    guidedMeditation: boolean;
    textAttachments: boolean;
    documentAttachments?: boolean;
    imageAttachments?: boolean;
    audioAttachments?: boolean;
    videoAttachments?: boolean;
    ocr?: boolean;
    voiceInput: boolean;
  };
  onSereneMind: () => void;
  onGuidedMeditation: () => void;
  onFocus: () => void;
  onBlur: () => void;
  onSlashCommand: (cmd: SlashCommandId) => void;
  'data-testid'?: string;
}

function ChatComposerInner({
  inputValue,
  inputRef,
  attachedFiles,
  onAddFile,
  onRemoveFile,
  onInputChange,
  onPaste,
  onKeyDown,
  onSubmit,
  onStop,
  isTyping,
  isStreaming,
  isAwaitingSereneMind,
  isQuotaExceeded,
  isListening,
  interimTranscript = '',
  voiceTransportMode,
  isHandsFreeVoice,
  currentLanguage,
  voiceEnabled,
  ttsEnabled,
  isSpeaking,
  inputFocused,
  isLandingMode,
  onVoiceToggle,
  onHandsFreeVoiceToggle,
  onOpenVoiceMode,
  onTtsToggle,
  onLanguageChange,
  capabilities,
  onSereneMind,
  onGuidedMeditation,
  onFocus,
  onBlur,
  onSlashCommand,
  'data-testid': dataTestId,
}: ChatComposerProps) {
  const { t } = useTranslation();
  const { toast } = useToast();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const lastSubmitTimeRef = useRef(0);
  const lastSubmittedTextRef = useRef('');
  const [isUploading, setIsUploading] = useState(false);

  // Auto-resize long drafts, then let the textarea itself scroll naturally.
  useEffect(() => {
    const el = inputRef?.current;
    if (!el) return;
    el.style.height = 'auto';
    const nextHeight = Math.min(Math.max(el.scrollHeight, 48), 240);
    el.style.height = `${nextHeight}px`;
    el.style.overflowY = el.scrollHeight > 240 ? 'auto' : 'hidden';
  }, [inputValue, inputRef]);

  const actionCapabilities = capabilities ?? {
    sereneMind: true,
    guidedMeditation: true,
    textAttachments: true,
    documentAttachments: true,
    imageAttachments: true,
    audioAttachments: true,
    videoAttachments: true,
    ocr: true,
    voiceInput: true,
  };
  const attachmentCapabilities = {
    text: actionCapabilities.textAttachments,
    documents: actionCapabilities.documentAttachments ?? actionCapabilities.textAttachments,
    images: actionCapabilities.imageAttachments ?? actionCapabilities.textAttachments,
    audio: actionCapabilities.audioAttachments ?? actionCapabilities.textAttachments,
    video: actionCapabilities.videoAttachments ?? actionCapabilities.textAttachments,
  };
  const attachmentsAvailable = Object.values(attachmentCapabilities).some(Boolean);
  const hasMoreActions = attachmentsAvailable || Boolean(onTtsToggle);
  const hasDraftContent = Boolean(inputValue.trim()) || (attachedFiles?.length ?? 0) > 0;
  const attachmentAccept = [
    ...(attachmentCapabilities.text ? ['.txt', '.md', '.markdown', '.csv', '.tsv', '.json', '.log', '.xml', '.html', '.htm', '.yaml', '.yml'] : []),
    ...(attachmentCapabilities.documents ? ['.pdf', '.docx', '.pptx', '.xlsx'] : []),
    ...(attachmentCapabilities.images ? ['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'] : []),
    ...(attachmentCapabilities.audio ? ['.mp3', '.wav', '.m4a', '.ogg', '.flac'] : []),
    ...(attachmentCapabilities.video ? ['.webm', '.mp4', '.mov', '.avi', '.mkv'] : []),
  ].join(',');

  const handleFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    if (file.size > CHAT_MAX_SINGLE_ATTACHMENT_BYTES) {
      toast?.({
        title: t('chat.attachmentTooLarge'),
        description: t('chat.attachmentSizeHint'),
        variant: 'destructive',
      });
      e.target.value = '';
      return;
    }

    setIsUploading(true);
    try {
      await onAddFile(file);
    } catch (error) {
      toast?.({
        title: t('common.error'),
        description: error instanceof Error ? error.message : t('common.retry'),
        variant: 'destructive',
      });
    } finally {
      setIsUploading(false);
      e.target.value = '';
    }
  };

  const handleFormSubmit = (_message: PromptInputMessage, e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const textToSubmit = _message?.text?.trim() || inputValue.trim() || inputRef?.current?.value?.trim() || '';
    if (!textToSubmit) {
      return;
    }
    const now = Date.now();
    if (lastSubmittedTextRef.current === textToSubmit && now - lastSubmitTimeRef.current < 400) {
      return; // prevent duplicate double-click / double-enter on identical text
    }
    lastSubmittedTextRef.current = textToSubmit;
    lastSubmitTimeRef.current = now;
    if (!(isTyping || isStreaming)) hapticAudio.playDispatchChime();
    onSubmit(e, textToSubmit);
  };

  return (
    <motion.div
      className="w-full max-w-3xl mx-auto py-2 sm:py-3 pb-[calc(env(safe-area-inset-bottom,0px)+0.5rem)]"
    >
      <PromptInput
        onSubmit={handleFormSubmit}
        role="form"
        aria-label={t('chat.messageComposer')}
        data-testid={dataTestId}
        className={`rounded-2xl border border-border/60 bg-card/95 transition-colors duration-200 overflow-visible ${
          inputFocused || isListening
            ? 'border-border/80 shadow-sm'
            : 'shadow-sm hover:border-border hover:shadow-md'
        }`}
      >
        {isAwaitingSereneMind && (
          <div className="flex items-center justify-between px-5 pt-4 pb-2 border-b border-border/40 bg-ojas/5 rounded-t-2xl">
            <span className="text-xs text-ojas-ink dark:text-ojas font-medium">
              {t('chat.sereneMindRequired')}
            </span>
            <button
              type="button"
              onClick={onSereneMind}
              className="px-3 py-1 rounded-full bg-gradient-to-r from-ojas to-ojas-light text-primary-foreground text-xs font-semibold hover:shadow-md transition-all"
            >
              {t('chat.openSereneMind')}
            </button>
          </div>
        )}

        {inputValue.startsWith('/') && (
        <div className="px-5 pt-3">
          <SlashCommandMenu
            input={inputValue}
            open
            onSelect={onSlashCommand}
            onClose={() => {
              const nativeInputValueSetter = Object.getOwnPropertyDescriptor(
                window.HTMLTextAreaElement.prototype, 'value'
              )?.set;
              if (nativeInputValueSetter && inputRef.current) {
                nativeInputValueSetter.call(inputRef.current, '');
                inputRef.current.dispatchEvent(new Event('input', { bubbles: true }));
              }
            }}
          />
        </div>
        )}

        <input
          type="file"
          ref={fileInputRef}
          onChange={handleFileChange}
          accept={attachmentAccept}
          className="hidden"
        />

        {attachedFiles && attachedFiles.length > 0 && (
          <div className="flex flex-wrap gap-2 px-5 pt-2 pb-1" dir="auto">
            {attachedFiles.map((file) => (
              <div
                key={file.id}
                className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-muted/40 border border-border/60 text-[11px] text-foreground/80 select-none"
              >
                <span className="font-medium text-ojas-ink dark:text-ojas font-mono truncate max-w-[120px]">
                  {file.name}
                </span>
                <span className="text-[9px] text-muted-foreground font-mono">
                  ({Math.round(file.content.length / 102.4) / 10} KB)
                </span>
                <button
                  type="button"
                  onClick={() => onRemoveFile(file.id)}
                  aria-label={`Remove file ${file.name}`}
                  className="min-h-[44px] min-w-[44px] sm:min-h-[28px] sm:min-w-[28px] p-2 rounded-full flex items-center justify-center hover:bg-muted text-muted-foreground hover:text-foreground active:scale-95 transition-all duration-200 ease-out focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1"
                >
                  <X className="w-3 h-3" />
                </button>
              </div>
            ))}
          </div>
        )}

        <div className="relative w-full">
          <PromptInputTextarea
            ref={inputRef as React.Ref<HTMLTextAreaElement>}
            data-tour="chat-input"
            value={inputValue}
            onChange={onInputChange}
            onPaste={onPaste}
            onKeyDown={onKeyDown}
            onFocus={onFocus}
            onBlur={onBlur}
            placeholder={
              isQuotaExceeded
                ? t('chat.quotaExceededPlaceholder', { defaultValue: 'You have reached your message limit for now. Please try again later.' })
                : isAwaitingSereneMind
                  ? t('chat.inputPlaceholderSereneMind')
                  : isListening
                    ? t('chat.inputPlaceholderListening')
                    : t('chat.inputPlaceholder')
            }
            rows={1}
            dir="auto"
            enterKeyHint="send"
            aria-label={t('chat.yourMessage') === 'chat.yourMessage' ? 'Your message' : t('chat.yourMessage')}
            className="!flex-none min-h-12 max-h-[240px] w-full cursor-text bg-transparent border-none outline-none resize-none px-4 py-3 text-foreground placeholder:text-muted-foreground/60 text-[15px] leading-relaxed scrollbar-spiritual rounded-xl focus-visible:ring-2 focus-visible:ring-ojas focus-visible:ring-offset-0 disabled:opacity-50 disabled:cursor-not-allowed"
            style={{
              scrollbarWidth: 'thin',
              scrollbarColor: 'hsl(var(--ojas-gold) / 0.5) transparent',
            }}
            disabled={isAwaitingSereneMind || isQuotaExceeded}
          />

        </div>

        {isListening && (
          <div
            data-testid="inline-dictation-bar"
            role="status"
            aria-live="polite"
            className="mx-3 mb-1.5 flex items-center justify-between gap-2.5 rounded-xl border border-ojas/25 bg-ojas/[0.06] px-3 py-1.5 text-xs"
          >
            <div className="flex min-w-0 items-center gap-2.5">
              <div className="flex items-center gap-0.5 h-4 shrink-0" aria-hidden="true">
                {[0, 1, 2, 3, 4].map((barIdx) => (
                  <motion.span
                    key={barIdx}
                    className="w-0.5 rounded-full bg-ojas"
                    animate={{ height: ['5px', '14px', '6px'] }}
                    transition={{
                      duration: 0.7,
                      repeat: Infinity,
                      ease: 'easeInOut',
                      delay: barIdx * 0.1,
                    }}
                  />
                ))}
              </div>
              <span className="truncate font-medium text-foreground">
                {interimTranscript.trim() || t('voice.statusListening', 'Listening...')}
              </span>
              {voiceTransportMode && (
                <span className="hidden sm:inline shrink-0 rounded-md bg-muted/70 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                  {voiceTransportMode === 'recording'
                    ? t('chat.voiceRecording', 'Voice recording')
                    : t('chat.voiceStreaming', 'Voice streaming')}
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={onVoiceToggle}
              aria-label={t('chat.stopSpeaking', 'Stop listening')}
              className="shrink-0 inline-flex items-center gap-1 rounded-lg bg-red-500/15 px-2 py-1 text-[11px] font-medium text-red-500 hover:bg-red-500/25 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ojas"
            >
              <Square className="w-2.5 h-2.5 fill-current" />
              <span>{t('common.stop', 'Stop')}</span>
            </button>
          </div>
        )}

        {isHandsFreeVoice && (
          <div className="mx-3 mb-1.5 flex items-center justify-between gap-3 rounded-xl border border-ojas/25 bg-ojas/5 px-3 py-2 text-xs">
            <div className="flex min-w-0 items-center gap-2 text-foreground">
              <Headphones className="w-3.5 h-3.5 text-ojas shrink-0" />
              <span className="truncate">{t('chat.voiceConversationOn', 'Voice conversation is on. Speak naturally and the answer will be read aloud.')}</span>
            </div>
            <button
              type="button"
              onClick={onHandsFreeVoiceToggle}
              className="shrink-0 rounded-lg px-2 py-1 text-[11px] font-medium text-muted-foreground hover:bg-muted hover:text-foreground"
            >
              {t('chat.stop', 'Stop')}
            </button>
          </div>
        )}

        <PromptInputFooter className="flex items-center gap-1 sm:gap-1.5 px-2.5 sm:px-3 pb-2.5 sm:pb-3 pt-2">
          <PromptInputTools>
            {hasMoreActions && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="min-h-[44px] min-w-[44px] sm:h-8 sm:w-8 rounded-full text-muted-foreground hover:text-foreground flex items-center justify-center"
                    aria-label={t('chat.moreActions')}
                  >
                    <Plus className="w-4 h-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" side="top" className="w-56">
                  {attachmentsAvailable && (
                    <DropdownMenuItem disabled={isUploading} onClick={() => fileInputRef.current?.click()}>
                      <FileText className="w-4 h-4 mr-2 text-ojas" />
                      {isUploading ? t('chat.processingAttachment', 'Processing attachment…') : t('chat.attachMedia', 'Attach media or document')}
                    </DropdownMenuItem>
                  )}
                  {onTtsToggle && (
                    <DropdownMenuItem onClick={onTtsToggle}>
                      {ttsEnabled ? (
                        <>
                          <VolumeX className="w-4 h-4 mr-2 text-ojas" />
                          <span>{t('chat.disableVoiceOutput', 'Disable voice output')}</span>
                        </>
                      ) : (
                        <>
                          <Volume2 className="w-4 h-4 mr-2 text-ojas" />
                          <span>{t('chat.enableVoiceOutput', 'Enable voice output')}</span>
                        </>
                      )}
                    </DropdownMenuItem>
                  )}
                </DropdownMenuContent>
              </DropdownMenu>
            )}

            <div className="hidden sm:block">
              <AssistantSwitcher variant="chip" />
            </div>
          </PromptInputTools>

          <div className="flex-1" />

          <PromptInputTools>
            {actionCapabilities.voiceInput && (
              <motion.div whileHover={{ scale: 1.05 }} whileTap={{ scale: 0.94 }} className="inline-flex">
                <Button
                  data-testid="start-voice-input-button"
                  type="button"
                  size="icon-sm"
                  variant="ghost"
                  onClick={onVoiceToggle}
                  aria-label={isListening ? t('chat.stopRecording') : t('chat.startVoiceInput')}
                  aria-pressed={isListening}
                  title={isListening ? t('chat.stopRecording') : t('chat.startVoiceInput')}
                  className={`min-h-[44px] min-w-[44px] sm:h-9 sm:w-9 rounded-full transition-all flex items-center justify-center ${
                    isListening
                      ? 'bg-red-500/15 text-red-500 hover:bg-red-500/25'
                      : 'text-muted-foreground hover:text-foreground'
                  }`}
                >
                  {isListening ? (
                    <span className="relative flex items-center justify-center">
                      <span className="absolute inline-flex h-5 w-5 rounded-full bg-red-500/30 motion-safe:animate-ping" />
                      <Mic className="w-4 h-4 relative" />
                    </span>
                  ) : (
                    <Mic className="w-4 h-4" />
                  )}
                </Button>
              </motion.div>
            )}

            {(isStreaming || isTyping) ? (
              <div className="flex items-center gap-1.5 sm:gap-2">
                <motion.div whileHover={{ scale: 1.05 }} whileTap={{ scale: 0.92 }} className="inline-flex">
                  <PromptInputSubmit
                    type="button"
                    size="icon-sm"
                    onClick={onStop}
                    className="min-h-[44px] min-w-[44px] sm:min-h-[36px] sm:min-w-[36px] sm:h-9 sm:w-9 rounded-xl bg-destructive/10 text-destructive hover:bg-destructive/20 border border-destructive/20 flex items-center justify-center transition-all duration-200 ease-out shadow-sm"
                    aria-label={t('chat.stop', 'Stop generating')}
                    title={t('chat.stopGenerating', 'Stop generating')}
                  >
                    <Square className="w-3.5 h-3.5 fill-current" />
                  </PromptInputSubmit>
                </motion.div>

                <motion.div whileHover={{ scale: 1.05 }} whileTap={{ scale: 0.92 }} className="inline-flex">
                  <PromptInputSubmit
                    type="submit"
                    size="icon-sm"
                    disabled={!inputValue.trim() || isAwaitingSereneMind || isQuotaExceeded || isUploading}
                    className="min-h-[44px] min-w-[44px] sm:min-h-[36px] sm:min-w-[36px] sm:h-9 sm:w-9 rounded-xl bg-ojas text-primary-foreground hover:bg-ojas-dark disabled:opacity-40 disabled:cursor-not-allowed shadow-sm hover:shadow-md transition-all duration-200 ease-out flex items-center justify-center"
                    aria-label={t('chat.queueMessage', 'Queue follow-up message')}
                    title={t('chat.queueMessage', 'Queue follow-up (sends automatically after current response)')}
                  >
                    <Send className="w-4 h-4" />
                  </PromptInputSubmit>
                </motion.div>
              </div>
            ) : (!hasDraftContent && actionCapabilities.voiceInput && onOpenVoiceMode) ? (
              <motion.div whileHover={{ scale: 1.05 }} whileTap={{ scale: 0.94 }} className="inline-flex">
                <Button
                  data-testid="open-voice-mode-button"
                  type="button"
                  size="icon-sm"
                  onClick={onOpenVoiceMode}
                  disabled={isAwaitingSereneMind || isQuotaExceeded}
                  aria-label={t('chat.voiceMode', 'Voice')}
                  title={t('voice.title', 'Sacred Voice Conversation')}
                  className="min-h-[44px] min-w-[44px] sm:h-9 sm:w-9 rounded-full bg-ojas text-primary-foreground hover:bg-ojas-dark disabled:opacity-40 disabled:cursor-not-allowed shadow-sm hover:shadow-md transition-all flex items-center justify-center"
                >
                  <AudioLines className="w-4 h-4" />
                </Button>
              </motion.div>
            ) : (
              <motion.div whileHover={{ scale: 1.04 }} whileTap={{ scale: 0.94 }} className="inline-flex">
                <PromptInputSubmit
                  type="submit"
                  size="icon-sm"
                  disabled={!inputValue.trim() || isAwaitingSereneMind || isQuotaExceeded || isUploading}
                  className="min-h-[44px] min-w-[44px] sm:h-9 sm:w-9 rounded-xl bg-ojas text-primary-foreground hover:bg-ojas-dark disabled:opacity-40 disabled:cursor-not-allowed shadow-sm hover:shadow-md transition-all flex items-center justify-center"
                  aria-label={t('chat.send') === 'chat.send' ? 'Send message' : t('chat.send')}
                >
                  <Send className="w-4 h-4" />
                </PromptInputSubmit>
              </motion.div>
            )}
          </PromptInputTools>
        </PromptInputFooter>
      </PromptInput>

      {isLandingMode && (
        <div className="mt-1.5 flex items-center justify-center gap-1.5 text-[10px] text-muted-foreground select-none">
          <span className="hidden sm:inline">{t('chat.keyboardHint', 'Enter to send · Shift+Enter for a new line')}</span>
          <span className="sm:hidden">{t('chat.aiCompanionNotice')}</span>
        </div>
      )}
    </motion.div>
  );
}

ChatComposerInner.displayName = 'ChatComposer';

export const ChatComposer = memo(ChatComposerInner);
