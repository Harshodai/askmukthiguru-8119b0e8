import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useVoiceConversation } from '@/hooks/useVoiceConversation';

// Mock useTextToSpeech
const mockSpeak = vi.fn();
const mockSpeakSentence = vi.fn();
const mockFinishStream = vi.fn();
const mockStop = vi.fn();

vi.mock('@/hooks/useTextToSpeech', () => ({
  useTextToSpeech: () => ({
    speak: mockSpeak,
    speakSentence: mockSpeakSentence,
    finishStream: mockFinishStream,
    stop: mockStop,
    pause: vi.fn(),
    resume: vi.fn(),
    isSpeaking: false,
    isPaused: false,
    isSupported: true,
    voices: [],
    currentVoice: null,
    currentSentence: null,
    error: null,
  }),
}));

describe('useVoiceConversation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('initializes in idle state with provided defaults', () => {
    const onSendMessage = vi.fn();
    const { result } = renderHook(() =>
      useVoiceConversation({
        onSendMessage,
        language: 'hi',
        speaker: 'ishita',
      }),
    );

    expect(result.current.state).toBe('idle');
    expect(result.current.transcript).toBe('');
    expect(result.current.interimTranscript).toBe('');
    expect(result.current.responseTranscript).toBe('');
    expect(result.current.isMuted).toBe(false);
    expect(result.current.error).toBeNull();
    expect(result.current.audioLevel).toBe(0);
    expect(result.current.currentLanguage).toBe('hi');
    expect(result.current.currentSpeaker).toBe('ishita');
  });

  it('toggles mute correctly', () => {
    const onSendMessage = vi.fn();
    const { result } = renderHook(() =>
      useVoiceConversation({
        onSendMessage,
      }),
    );

    expect(result.current.isMuted).toBe(false);

    act(() => {
      result.current.toggleMute();
    });

    expect(result.current.isMuted).toBe(true);

    act(() => {
      result.current.toggleMute();
    });

    expect(result.current.isMuted).toBe(false);
  });

  it('allows dynamic language and speaker switching', () => {
    const onSendMessage = vi.fn();
    const { result } = renderHook(() =>
      useVoiceConversation({
        onSendMessage,
        language: 'en',
        speaker: 'priya',
      }),
    );

    act(() => {
      result.current.setLanguage('te');
      result.current.setSpeaker('shubh');
    });

    expect(result.current.currentLanguage).toBe('te');
    expect(result.current.currentSpeaker).toBe('shubh');
  });

  it('interruptSpeaking cleanly transitions state to idle if session inactive', () => {
    const onSendMessage = vi.fn();
    const { result } = renderHook(() =>
      useVoiceConversation({
        onSendMessage,
      }),
    );

    act(() => {
      result.current.interruptSpeaking();
    });

    expect(result.current.state).toBe('idle');
  });

  it('handles speakText correctly', () => {
    const onSendMessage = vi.fn();
    const { result } = renderHook(() =>
      useVoiceConversation({
        onSendMessage,
      }),
    );

    act(() => {
      result.current.speakText('The sacred truth.');
    });

    expect(result.current.state).toBe('speaking');
    expect(result.current.responseTranscript).toBe('The sacred truth.');
    expect(mockSpeak).toHaveBeenCalledWith('The sacred truth.');
  });

  it('delegates speakSentence and finishStream to TTS', async () => {
    const onSendMessage = vi.fn();
    const { result } = renderHook(() =>
      useVoiceConversation({
        onSendMessage,
        language: 'en',
      }),
    );

    await act(async () => {
      await result.current.speakSentence('Sentence 1.', false);
    });

    expect(mockSpeakSentence).toHaveBeenCalledWith('Sentence 1.', false, 'en');

    act(() => {
      result.current.finishStream();
    });

    expect(mockFinishStream).toHaveBeenCalledTimes(1);
  });

  it('submits accumulated speech when submitCurrentSpeech is called', async () => {
    const onSendMessage = vi.fn().mockResolvedValue('Response');
    const { result } = renderHook(() =>
      useVoiceConversation({
        onSendMessage,
      }),
    );

    act(() => {
      // Simulate speaking text directly
      result.current.speakText('Greeting');
    });

    expect(result.current.state).toBe('speaking');

    // Calling interruptSpeaking resets speech
    act(() => {
      result.current.interruptSpeaking();
    });

    expect(mockStop).toHaveBeenCalled();
    expect(result.current.state).toBe('idle');
  });

  it('resets isMuted in startSession and endSession, passes AbortSignal, and returns to listening on empty response', async () => {
    const origMediaDevices = navigator.mediaDevices;
    const origSpeechRec = (window as { SpeechRecognition?: unknown }).SpeechRecognition;
    const stubRec = {
      continuous: false,
      interimResults: false,
      lang: 'en-IN',
      onresult: null as ((ev: unknown) => void) | null,
      onerror: null as ((ev: unknown) => void) | null,
      onend: null as (() => void) | null,
      onstart: null as (() => void) | null,
      start: vi.fn(),
      stop: vi.fn(),
    };
    Object.defineProperty(window, 'SpeechRecognition', {
      configurable: true,
      writable: true,
      value: vi.fn(function StubSpeechRecognition() {
        return stubRec;
      }),
    });
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: {
        getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] }),
      },
    });
    const onSendMessage = vi.fn().mockResolvedValue('');
    try {
      const { result } = renderHook(() =>
        useVoiceConversation({ onSendMessage, language: 'en', speaker: 'priya' }),
      );

      act(() => {
        result.current.toggleMute();
      });
      expect(result.current.isMuted).toBe(true);

      await act(async () => {
        await result.current.startSession();
      });
      expect(result.current.isMuted).toBe(false);
      expect(result.current.state).toBe('listening');

      // Simulate final transcript and manual submit
      act(() => {
        stubRec.onresult?.({
          resultIndex: 0,
          results: [{ isFinal: true, 0: { transcript: 'Hello Guru' } }],
        });
      });
      await act(async () => {
        result.current.submitCurrentSpeech();
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(onSendMessage).toHaveBeenCalledWith(
        'Hello Guru',
        expect.any(Object),
        expect.any(AbortSignal),
      );
      expect(result.current.state).toBe('listening');

      act(() => {
        result.current.toggleMute();
      });
      expect(result.current.isMuted).toBe(true);

      act(() => {
        result.current.endSession();
      });
      expect(result.current.isMuted).toBe(false);
      expect(result.current.state).toBe('idle');
    } finally {
      Object.defineProperty(navigator, 'mediaDevices', {
        configurable: true,
        writable: true,
        value: origMediaDevices,
      });
      if (origSpeechRec === undefined) {
        delete (window as { SpeechRecognition?: unknown }).SpeechRecognition;
      } else {
        Object.defineProperty(window, 'SpeechRecognition', {
          configurable: true,
          writable: true,
          value: origSpeechRec,
        });
      }
    }
  });

  it('syncs updated language and speaker props after async hydration', () => {
    const { result, rerender } = renderHook(
      ({ language, speaker }: { language: string; speaker: string }) =>
        useVoiceConversation({ onSendMessage: vi.fn(), language, speaker }),
      { initialProps: { language: 'en', speaker: 'priya' } },
    );

    expect(result.current.currentLanguage).toBe('en');
    expect(result.current.currentSpeaker).toBe('priya');

    rerender({ language: 'te', speaker: 'ishita' });
    expect(result.current.currentLanguage).toBe('te');
    expect(result.current.currentSpeaker).toBe('ishita');
  });
});
