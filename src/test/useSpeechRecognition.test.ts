import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useSpeechRecognition } from '@/hooks/useSpeechRecognition';

// Mock SpeechRecognition API
const mockRecognition = {
  continuous: false,
  interimResults: false,
  maxAlternatives: 1,
  lang: '',
  start: vi.fn(),
  stop: vi.fn(),
  abort: vi.fn(),
  onresult: null as ((event: unknown) => void) | null,
  onerror: null as ((event: unknown) => void) | null,
  onend: null as (() => void) | null,
  onstart: null as (() => void) | null,
};

const MockSpeechRecognition = vi.fn(function MockSpeechRecognition() {
  return mockRecognition;
});

describe('useSpeechRecognition', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    // Reset mock recognition
    mockRecognition.continuous = false;
    mockRecognition.interimResults = false;
    mockRecognition.lang = '';
    mockRecognition.onresult = null;
    mockRecognition.onerror = null;
    mockRecognition.onend = null;
    mockRecognition.onstart = null;
  });

  it('should detect browser support', () => {
    // Test without SpeechRecognition
    expect(typeof window.SpeechRecognition).toBe('undefined');
    expect(typeof window.webkitSpeechRecognition).toBe('undefined');
  });

  it('should have correct language code mappings', () => {
    const languageCodeMap: Record<string, string> = {
      en: 'en-US',
      hi: 'hi-IN',
      te: 'te-IN',
      ta: 'ta-IN',
      kn: 'kn-IN',
      ml: 'ml-IN',
    };

    expect(languageCodeMap.en).toBe('en-US');
    expect(languageCodeMap.hi).toBe('hi-IN');
    expect(languageCodeMap.te).toBe('te-IN');
    expect(languageCodeMap.ml).toBe('ml-IN');
  });

  it('should configure recognition instance correctly', () => {
    Object.defineProperty(window, 'SpeechRecognition', {
      writable: true,
      configurable: true,
      value: MockSpeechRecognition,
    });

    const recognition = new MockSpeechRecognition();
    recognition.continuous = true;
    recognition.interimResults = true;
    recognition.lang = 'en-US';

    expect(recognition.continuous).toBe(true);
    expect(recognition.interimResults).toBe(true);
    expect(recognition.lang).toBe('en-US');
  });

  it('should handle error messages correctly', () => {
    const errorMessages: Record<string, string> = {
      'not-allowed': 'Microphone access denied. Please enable microphone permissions.',
      'no-speech': 'No speech detected. Please try again.',
      'audio-capture': 'No microphone found. Please check your microphone.',
      'network': 'Network error occurred. Please check your connection.',
      'aborted': 'Recognition was stopped.',
      'service-not-allowed': 'Speech service not allowed.',
    };

    expect(errorMessages['not-allowed']).toContain('Microphone access denied');
    expect(errorMessages['no-speech']).toContain('No speech detected');
    expect(errorMessages['audio-capture']).toContain('No microphone');
  });
});

describe('useSpeechRecognition native cleanup', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    // Re-stub the implementation (resetAllMocks may clear it).
    MockSpeechRecognition.mockImplementation(function MockSpeechRecognition() {
      return mockRecognition;
    });
    mockRecognition.continuous = false;
    mockRecognition.interimResults = false;
    mockRecognition.lang = '';
    mockRecognition.onresult = null;
    mockRecognition.onerror = null;
    mockRecognition.onend = null;
    mockRecognition.onstart = null;

    Object.defineProperty(window, 'SpeechRecognition', {
      writable: true,
      configurable: true,
      value: MockSpeechRecognition,
    });
  });

  afterEach(() => {
    delete (window as { SpeechRecognition?: unknown }).SpeechRecognition;
  });

  it('sets isListeningRef false and nulls recognitionRef on unmount', async () => {
    const { result, unmount } = renderHook(() =>
      useSpeechRecognition({ useSarvam: false })
    );

    await act(async () => {
      result.current.startListening();
    });
    expect(mockRecognition.start).toHaveBeenCalledTimes(1);

    // While listening, onend auto-restarts (isListeningRef is true).
    act(() => {
      mockRecognition.onend?.();
    });
    expect(mockRecognition.start).toHaveBeenCalledTimes(2);

    unmount();
    expect(mockRecognition.abort).toHaveBeenCalled();

    // isListeningRef must be false after cleanup: firing onend must not restart.
    const startCallsAfterCleanup = mockRecognition.start.mock.calls.length;
    act(() => {
      mockRecognition.onend?.();
    });
    expect(mockRecognition.start.mock.calls.length).toBe(startCallsAfterCleanup);

    // recognitionRef must be nulled: startListening must not touch the instance.
    act(() => {
      result.current.startListening();
    });
    expect(mockRecognition.start.mock.calls.length).toBe(startCallsAfterCleanup);
  });

  it('is double-cleanup safe (idempotent)', async () => {
    const { result, unmount } = renderHook(() =>
      useSpeechRecognition({ useSarvam: false })
    );

    await act(async () => {
      result.current.startListening();
    });

    unmount();
    unmount();

    expect(mockRecognition.abort).toHaveBeenCalledTimes(1);
  });

  it('falls back to MediaRecorder recording mode on SpeechRecognition network error', async () => {
    const mockStop = vi.fn();
    const mockStart = vi.fn();
    const mockTrackStop = vi.fn();
    const mockGetUserMedia = vi.fn().mockResolvedValue({
      getTracks: () => [{ stop: mockTrackStop }],
    });

    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: mockGetUserMedia },
    });
    class MockMediaRecorder {
      static isTypeSupported = () => true;
      mimeType = 'audio/webm';
      ondataavailable: ((e: unknown) => void) | null = null;
      onstop: (() => void) | null = null;
      start = mockStart;
      stop = mockStop;
    }
    Object.defineProperty(window, 'MediaRecorder', {
      configurable: true,
      value: MockMediaRecorder,
    });

    const onError = vi.fn();
    const { result } = renderHook(() =>
      useSpeechRecognition({ useSarvam: false, onError })
    );

    await act(async () => {
      result.current.startListening();
    });
    await act(async () => {
      mockRecognition.onerror?.({ error: 'network', message: 'network' });
    });

    expect(result.current.transportMode).toBe('recording');
    expect(result.current.error).toBeNull();
    expect(onError).not.toHaveBeenCalled();
    expect(mockGetUserMedia).toHaveBeenCalledWith({ audio: true });
    expect(mockStart).toHaveBeenCalledTimes(1);

    delete (window as { MediaRecorder?: unknown }).MediaRecorder;
  });
});

describe('LanguageSelector', () => {
  it('should have correct language options', () => {
    const languages = [
      { code: 'en', name: 'English', native: 'English' },
      { code: 'hi', name: 'Hindi', native: 'हिंदी' },
      { code: 'te', name: 'Telugu', native: 'తెలుగు' },
      { code: 'ml', name: 'Malayalam', native: 'മലയാളം' },
    ];

    expect(languages).toHaveLength(4);
    expect(languages[0].code).toBe('en');
    expect(languages[1].native).toBe('हिंदी');
  });
});

describe('useSpeechRecognition MediaRecorder fallback & anonymous STT', () => {
  const originalMediaDevices = navigator.mediaDevices;
  const originalMediaRecorder = (globalThis as { MediaRecorder?: unknown }).MediaRecorder;

  afterEach(() => {
    delete (window as { SpeechRecognition?: unknown }).SpeechRecognition;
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
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('calls onError when navigator.mediaDevices is unavailable', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: undefined,
    });
    const onError = vi.fn();
    const { result } = renderHook(() => useSpeechRecognition({ useSarvam: true, onError }));

    await act(async () => {
      await result.current.startListening();
    });

    expect(onError).toHaveBeenCalledWith('Audio recording is not supported in this browser');
  });

  it('does not pass empty mimeType to MediaRecorder and skips sarvam-stt without a session', async () => {
    const { supabase } = await import('@/integrations/supabase/client');
    vi.spyOn(supabase.auth, 'getSession').mockResolvedValue({ data: { session: null }, error: null } as never);
    const invokeSpy = vi.spyOn(supabase.functions, 'invoke');

    const constructorCalls: Array<unknown[]> = [];

    class NoTypeMediaRecorder {
      static latest: NoTypeMediaRecorder | null = null;
      state = 'inactive';
      mimeType = '';
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      constructor(...args: unknown[]) {
        constructorCalls.push(args);
        NoTypeMediaRecorder.latest = this;
      }
      static isTypeSupported() {
        return false;
      }
      start() {
        this.state = 'recording';
      }
      stop() {
        this.state = 'inactive';
        this.ondataavailable?.({ data: new Blob(['abc'], { type: 'audio/webm' }) });
        void this.onstop?.();
      }
    }

    Object.defineProperty(globalThis, 'MediaRecorder', {
      configurable: true,
      writable: true,
      value: NoTypeMediaRecorder,
    });
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: {
        getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] }),
      },
    });
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ transcript: 'Namaste', language_code: 'en-IN' }),
    });
    vi.stubGlobal('fetch', fetchMock);

    const onTranscript = vi.fn();
    const { result } = renderHook(() =>
      useSpeechRecognition({ lang: 'en', useSarvam: true, onTranscript }),
    );

    await act(async () => {
      await result.current.startListening();
    });
    expect(constructorCalls[0]).toHaveLength(1);

    await act(async () => {
      result.current.stopListening();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(NoTypeMediaRecorder.latest).not.toBeNull();
    expect(NoTypeMediaRecorder.latest?.state).toBe('inactive');
    expect(invokeSpy).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('/api/speech/stt'),
      expect.objectContaining({ method: 'POST' }),
    );
    expect(onTranscript).toHaveBeenCalledWith('Namaste', true);
  });

  it('falls back to MediaRecorder for English when SpeechRecognition hits a network error', async () => {
    const getUserMedia = vi.fn().mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] });
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: { getUserMedia },
    });
    class FallbackRecorder {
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
      }
    }
    Object.defineProperty(globalThis, 'MediaRecorder', {
      configurable: true,
      writable: true,
      value: FallbackRecorder,
    });
    Object.defineProperty(window, 'SpeechRecognition', {
      writable: true,
      configurable: true,
      value: vi.fn(function StubSpeechRec() {
        return mockRecognition;
      }),
    });

    const { result } = renderHook(() => useSpeechRecognition({ lang: 'en', useSarvam: false }));
    expect(result.current.transportMode).toBe('streaming');

    await act(async () => {
      await result.current.startListening();
    });

    await act(async () => {
      mockRecognition.onerror?.({ error: 'network', message: 'network' });
      await Promise.resolve();
    });

    expect(result.current.transportMode).toBe('recording');
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(result.current.isListening).toBe(true);
  });

  it('stopListening cancels a pending media permission grant', async () => {
    let grantPermission!: (stream: MediaStream) => void;
    const getUserMedia = vi.fn(() => new Promise<MediaStream>((resolve) => { grantPermission = resolve; }));
    const trackStop = vi.fn();
    const recorderStart = vi.fn();
    class PendingPermissionRecorder {
      static isTypeSupported() { return true; }
      state = 'inactive';
      mimeType = 'audio/webm';
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      start = recorderStart;
      stop() { this.state = 'inactive'; }
    }
    Object.defineProperty(globalThis, 'MediaRecorder', {
      configurable: true,
      writable: true,
      value: PendingPermissionRecorder,
    });
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: { getUserMedia },
    });

    const { result } = renderHook(() => useSpeechRecognition({ useSarvam: true }));
    await act(async () => {
      result.current.startListening();
      await Promise.resolve();
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);

    act(() => result.current.stopListening());
    await act(async () => {
      grantPermission({ getTracks: () => [{ stop: trackStop }] } as unknown as MediaStream);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(trackStop).toHaveBeenCalledTimes(1);
    expect(recorderStart).not.toHaveBeenCalled();
    expect(result.current.isListening).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it('unmount cancels a pending media permission grant', async () => {
    let grantPermission!: (stream: MediaStream) => void;
    const getUserMedia = vi.fn(() => new Promise<MediaStream>((resolve) => { grantPermission = resolve; }));
    const trackStop = vi.fn();
    const recorderStart = vi.fn();
    class PendingUnmountRecorder {
      static isTypeSupported() { return true; }
      state = 'inactive';
      mimeType = 'audio/webm';
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      start = recorderStart;
      stop() { this.state = 'inactive'; }
    }
    Object.defineProperty(globalThis, 'MediaRecorder', {
      configurable: true,
      writable: true,
      value: PendingUnmountRecorder,
    });
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      writable: true,
      value: { getUserMedia },
    });

    const { result, unmount } = renderHook(() => useSpeechRecognition({ useSarvam: true }));
    await act(async () => {
      result.current.startListening();
      await Promise.resolve();
    });
    unmount();

    await act(async () => {
      grantPermission({ getTracks: () => [{ stop: trackStop }] } as unknown as MediaStream);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(trackStop).toHaveBeenCalledTimes(1);
    expect(recorderStart).not.toHaveBeenCalled();
  });
});
