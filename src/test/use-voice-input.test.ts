import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useVoiceInput } from '@/hooks/useVoiceInput';

describe('useVoiceInput', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('returns supported=false when MediaRecorder absent', () => {
    const orig = (globalThis as { MediaRecorder?: unknown }).MediaRecorder;
    try {
      delete (globalThis as { MediaRecorder?: unknown }).MediaRecorder;
      const { result } = renderHook(() => useVoiceInput());
      expect(result.current.supported).toBe(false);
    } finally {
      (globalThis as { MediaRecorder?: unknown }).MediaRecorder = orig;
    }
  });

  it('start sets error when not supported', async () => {
    const orig = (globalThis as { MediaRecorder?: unknown }).MediaRecorder;
    try {
      delete (globalThis as { MediaRecorder?: unknown }).MediaRecorder;
      const { result } = renderHook(() => useVoiceInput());
      await act(async () => {
        await result.current.start();
      });
      expect(result.current.error).toBe('Voice input not supported');
    } finally {
      (globalThis as { MediaRecorder?: unknown }).MediaRecorder = orig;
    }
  });

  it('reset clears transcript and error', () => {
    const { result } = renderHook(() => useVoiceInput());
    act(() => {
      result.current.setTranscript('hi');
    });
    act(() => result.current.reset());
    expect(result.current.transcript).toBe('');
    expect(result.current.error).toBeNull();
  });

  it('stop() preserves recorded chunks and generation until onstop finishes transcribing', async () => {
    const origMediaDevices = navigator.mediaDevices;
    const origMediaRecorder = (globalThis as { MediaRecorder?: unknown }).MediaRecorder;
    try {
      class StubRecorder {
        state = 'inactive';
        mimeType = 'audio/webm';
        ondataavailable: ((e: { data: Blob }) => void) | null = null;
        onstop: (() => void) | null = null;
        start() {
          this.state = 'recording';
          this.ondataavailable?.({ data: new Blob(['audio-data'], { type: 'audio/webm' }) });
        }
        stop() {
          this.state = 'inactive';
          setTimeout(() => {
            void this.onstop?.();
          }, 0);
        }
      }
      Object.defineProperty(globalThis, 'MediaRecorder', {
        configurable: true,
        writable: true,
        value: StubRecorder,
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
        json: async () => ({ transcript: 'Om Shanti' }),
      });
      vi.stubGlobal('fetch', fetchMock);

      const { result } = renderHook(() => useVoiceInput());
      await act(async () => {
        await result.current.start();
      });
      expect(result.current.isListening).toBe(true);

      await act(async () => {
        result.current.stop();
        await new Promise((r) => setTimeout(r, 20));
      });

      expect(result.current.isListening).toBe(false);
      expect(fetchMock).toHaveBeenCalledWith(
        expect.stringContaining('/api/speech/stt'),
        expect.objectContaining({ method: 'POST' }),
      );
      expect(result.current.transcript).toBe('Om Shanti');
    } finally {
      Object.defineProperty(navigator, 'mediaDevices', {
        configurable: true,
        writable: true,
        value: origMediaDevices,
      });
      Object.defineProperty(globalThis, 'MediaRecorder', {
        configurable: true,
        writable: true,
        value: origMediaRecorder,
      });
      vi.unstubAllGlobals();
    }
  });

  it('stop() cancels a pending microphone permission request before recording starts', async () => {
    const origMediaDevices = navigator.mediaDevices;
    const origMediaRecorder = (globalThis as { MediaRecorder?: unknown }).MediaRecorder;
    let grantPermission!: (stream: MediaStream) => void;
    const getUserMedia = vi.fn(() => new Promise<MediaStream>((resolve) => { grantPermission = resolve; }));
    const trackStop = vi.fn();
    const recorderStart = vi.fn();
    class StubRecorder {
      state = 'inactive';
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      start = recorderStart;
      stop() { this.state = 'inactive'; }
    }

    try {
      Object.defineProperty(globalThis, 'MediaRecorder', {
        configurable: true,
        writable: true,
        value: StubRecorder,
      });
      Object.defineProperty(navigator, 'mediaDevices', {
        configurable: true,
        writable: true,
        value: { getUserMedia },
      });
      const { result } = renderHook(() => useVoiceInput());
      let startPromise!: Promise<void>;
      await act(async () => {
        startPromise = result.current.start();
        await Promise.resolve();
      });
      expect(getUserMedia).toHaveBeenCalledTimes(1);

      act(() => result.current.stop());
      const stream = { getTracks: () => [{ stop: trackStop }] } as unknown as MediaStream;
      await act(async () => {
        grantPermission(stream);
        await startPromise;
      });

      expect(trackStop).toHaveBeenCalledTimes(1);
      expect(recorderStart).not.toHaveBeenCalled();
      expect(result.current.isListening).toBe(false);
      expect(result.current.error).toBeNull();
    } finally {
      Object.defineProperty(navigator, 'mediaDevices', {
        configurable: true,
        writable: true,
        value: origMediaDevices,
      });
      Object.defineProperty(globalThis, 'MediaRecorder', {
        configurable: true,
        writable: true,
        value: origMediaRecorder,
      });
    }
  });
});
