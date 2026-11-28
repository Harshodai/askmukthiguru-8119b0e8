import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { BrowserRouter } from 'react-router-dom';
import { TooltipProvider } from '@/components/ui/tooltip';
import { useSpeechRecognition } from '@/hooks/useSpeechRecognition';
import { useVoiceInput } from '@/hooks/useVoiceInput';
import { useVoiceConversation } from '@/hooks/useVoiceConversation';
import { useTextToSpeech } from '@/hooks/useTextToSpeech';
import { ChatComposer } from '@/components/chat/ChatComposer';
import { VoiceModeModal } from '@/components/chat/VoiceModeModal';

const mockStopTts = vi.fn();

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <BrowserRouter>
    <TooltipProvider>{children}</TooltipProvider>
  </BrowserRouter>
);

describe('Workstream B: voice permission denial, playback cancellation, and text recovery', () => {
  const originalMediaDevices = navigator.mediaDevices;
  const originalMediaRecorder = (globalThis as { MediaRecorder?: unknown }).MediaRecorder;

  beforeEach(() => {
    vi.clearAllMocks();
    class StubMediaRecorder {
      state = 'inactive';
      mimeType = 'audio/webm';
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      static isTypeSupported() {
        return true;
      }
      start() {
        this.state = 'recording';
      }
      stop() {
        this.state = 'inactive';
        this.onstop?.();
      }
    }
    Object.defineProperty(globalThis, 'MediaRecorder', {
      configurable: true,
      writable: true,
      value: StubMediaRecorder,
    });
  });

  afterEach(() => {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: originalMediaDevices,
    });
    Object.defineProperty(globalThis, 'MediaRecorder', {
      configurable: true,
      writable: true,
      value: originalMediaRecorder,
    });
    vi.unstubAllGlobals();
  });

  it('useSpeechRecognition surfaces permission denial and stops listening cleanly', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: {
        getUserMedia: vi.fn().mockRejectedValue(new DOMException('Permission denied', 'NotAllowedError')),
      },
    });
    const onError = vi.fn();
    const { result } = renderHook(() => useSpeechRecognition({ useSarvam: true, onError }));

    expect(result.current.isSupported).toBe(true);
    expect(result.current.transportMode).toBe('recording');
    await act(async () => {
      await result.current.startListening();
    });

    expect(result.current.isListening).toBe(false);
    expect(result.current.error).toBe('Microphone permission denied or microphone not found.');
    expect(onError).toHaveBeenCalledWith('Microphone permission denied or microphone not found.');
  });

  it('useVoiceInput surfaces permission denial without leaving recording active', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: {
        getUserMedia: vi.fn().mockRejectedValue(new DOMException('Permission denied', 'NotAllowedError')),
      },
    });

    const { result } = renderHook(() => useVoiceInput());
    expect(result.current.supported).toBe(true);

    await act(async () => {
      await result.current.start();
    });

    expect(result.current.isListening).toBe(false);
    expect(result.current.error).toBe('Microphone access denied');
  });

  it('useVoiceConversation transitions to idle with denial error when mic is denied', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: {
        getUserMedia: vi.fn().mockRejectedValue(new DOMException('Permission denied', 'NotAllowedError')),
      },
    });

    const { result } = renderHook(() =>
      useVoiceConversation({ onSendMessage: vi.fn(), language: 'en', speaker: 'priya' }),
    );

    await act(async () => {
      await result.current.startSession();
    });

    expect(result.current.state).toBe('idle');
    expect(result.current.error).toBe('Microphone access denied. Please grant permission to continue.');
  });

  it('useTextToSpeech.stop aborts in-flight TTS requests and resets speaking state', async () => {
    let capturedSignal: AbortSignal | undefined;
    vi.stubGlobal(
      'fetch',
      vi.fn((_url: string, init?: RequestInit) => {
        capturedSignal = init?.signal ?? undefined;
        return new Promise((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            reject(new DOMException('Aborted', 'AbortError'));
          });
        });
      }),
    );

    const { result } = renderHook(() => useTextToSpeech({ lang: 'hi', speaker: 'priya' }));
    await act(async () => {
      void result.current.speakSentence('First sentence.', false, 'hi');
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(result.current.isSpeaking).toBe(true);
    expect(capturedSignal?.aborted).toBe(false);

    act(() => {
      result.current.stop();
    });

    expect(capturedSignal?.aborted).toBe(true);
    expect(result.current.isSpeaking).toBe(false);
    expect(result.current.currentSentence).toBeNull();
  });

  it('ChatComposer hides mic button when voiceInput capability is unavailable while keeping text recovery functional', async () => {
    const onSubmit = vi.fn((e?: React.FormEvent) => e?.preventDefault());
    const onInputChange = vi.fn();
    render(
      <ChatComposer
        inputValue="Typed fallback message"
        inputRef={{ current: null }}
        attachedFiles={[]}
        onAddFile={vi.fn()}
        onRemoveFile={vi.fn()}
        onInputChange={onInputChange}
        onKeyDown={vi.fn()}
        onSubmit={onSubmit}
        onStop={vi.fn()}
        isTyping={false}
        isStreaming={false}
        isAwaitingSereneMind={false}
        isListening={false}
        currentLanguage="en"
        voiceEnabled={false}
        ttsEnabled={false}
        isSpeaking={false}
        inputFocused={false}
        isLandingMode={false}
        onVoiceToggle={vi.fn()}
        onOpenVoiceMode={vi.fn()}
        onTtsToggle={vi.fn()}
        onLanguageChange={vi.fn()}
        onSereneMind={vi.fn()}
        onGuidedMeditation={vi.fn()}
        onFocus={vi.fn()}
        onBlur={vi.fn()}
        onSlashCommand={vi.fn()}
        isHandsFreeVoice={false}
        onHandsFreeVoiceToggle={vi.fn()}
        capabilities={{
          sereneMind: true,
          guidedMeditation: true,
          textAttachments: true,
          documentAttachments: true,
          imageAttachments: true,
          audioAttachments: true,
          videoAttachments: true,
          ocr: true,
          voiceInput: false,
        }}
      />,
      { wrapper },
    );

    expect(screen.queryByTestId('start-voice-input-button')).toBeNull();
    fireEvent.keyDown(screen.getByRole('button', { name: /more actions/i }), { key: 'Enter' });
    expect(await screen.findByRole('menu')).toBeVisible();
    expect(screen.queryByRole('menuitem', { name: /voice mode/i })).toBeNull();
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    const textbox = screen.getByRole('textbox');
    expect(textbox).toBeEnabled();
    const submitBtn = screen.getByRole('button', { name: /send message/i });
    expect(submitBtn).toBeEnabled();
    fireEvent.submit(textbox.closest('form')!);
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
  });

  it('VoiceModeModal exposes interrupt control while speaking and retry on error', () => {
    const onInterrupt = vi.fn();
    const onRetry = vi.fn();
    const { rerender } = render(
      <VoiceModeModal
        isOpen={true}
        onClose={vi.fn()}
        state="speaking"
        transcript="What is stillness?"
        interimTranscript=""
        responseTranscript="Stillness is undivided awareness."
        audioLevel={0.4}
        isMuted={false}
        isSpeaking={true}
        error={null}
        currentLanguage="en"
        currentSpeaker="priya"
        onToggleMute={vi.fn()}
        onInterrupt={onInterrupt}
        onSubmitSpeech={vi.fn()}
        onLanguageChange={vi.fn()}
        onSpeakerChange={vi.fn()}
        onRetry={onRetry}
      />,
    );

    fireEvent.click(screen.getByTestId('voice-interrupt-button'));
    expect(onInterrupt).toHaveBeenCalledTimes(1);

    rerender(
      <VoiceModeModal
        isOpen={true}
        onClose={vi.fn()}
        state="idle"
        transcript=""
        interimTranscript=""
        responseTranscript=""
        audioLevel={0}
        isMuted={false}
        isSpeaking={false}
        error="Microphone access denied. Please grant permission to continue."
        currentLanguage="en"
        currentSpeaker="priya"
        onToggleMute={vi.fn()}
        onInterrupt={onInterrupt}
        onSubmitSpeech={vi.fn()}
        onLanguageChange={vi.fn()}
        onSpeakerChange={vi.fn()}
        onRetry={onRetry}
      />,
    );

    expect(screen.getAllByText(/Microphone access denied/i).length).toBeGreaterThanOrEqual(1);
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(mockStopTts).not.toHaveBeenCalled();
  });

  it('ships complete voice and consent translations with placeholder parity across all 7 locales', () => {
    const localesDir = join(process.cwd(), 'src', 'locales');
    const en = JSON.parse(readFileSync(join(localesDir, 'en.json'), 'utf8')) as Record<string, unknown>;
    const getPath = (obj: Record<string, unknown>, path: string): unknown =>
      path.split('.').reduce<unknown>((acc, part) => (acc && typeof acc === 'object' ? (acc as Record<string, unknown>)[part] : undefined), obj);

    const voiceAndConsentKeys = [
      'voice.title',
      'voice.subtitle',
      'voice.statusReady',
      'voice.statusListening',
      'voice.statusThinking',
      'voice.statusSpeaking',
      'voice.statusMuted',
      'voice.statusError',
      'voice.interrupt',
      'voice.mute',
      'voice.unmute',
      'voice.sendNow',
      'chat.startVoiceInput',
      'chat.stopRecording',
      'chat.voiceError',
      'chat.voiceNotSupported',
      'chat.voiceNotSupportedDesc',
      'chat.voiceConversation',
      'chat.turnOffVoiceConversation',
      'chat.voiceStreaming',
      'chat.voiceRecording',
      'chat.comprehensionPrompt',
      'chat.comprehensionUnderstood',
      'chat.comprehensionExample',
      'chat.comprehensionSaved',
      'chat.comprehensionError',
      'chat.memorySettings.title',
      'chat.memorySettings.recordingLabel',
      'chat.memorySettings.pauseAction',
      'chat.memorySettings.resumeAction',
      'common.accept',
      'common.reject',
      'common.cookiesConsent',
    ];

    const placeholders = (text: string): string[] =>
      Array.from(text.matchAll(/\{\{[^}]+\}\}/g), (m) => m[0]).sort();

    for (const locale of ['en', 'hi', 'kn', 'ml', 'mr', 'ta', 'te']) {
      const data = JSON.parse(readFileSync(join(localesDir, `${locale}.json`), 'utf8')) as Record<string, unknown>;
      for (const key of voiceAndConsentKeys) {
        const enVal = getPath(en, key);
        const locVal = getPath(data, key);
        expect(typeof enVal, `en missing ${key}`).toBe('string');
        expect(typeof locVal, `${locale} missing ${key}`).toBe('string');
        expect((locVal as string).trim().length, `${locale} empty ${key}`).toBeGreaterThan(0);
        expect(placeholders(locVal as string), `${locale} placeholder mismatch ${key}`).toEqual(
          placeholders(enVal as string),
        );
      }
    }
  });
});
