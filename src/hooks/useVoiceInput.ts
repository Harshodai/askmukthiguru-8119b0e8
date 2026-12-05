import { useCallback, useEffect, useRef, useState } from 'react';
import i18n from '@/i18n';
import { BACKEND_URL } from '@/lib/backendUrl';

const LANG_BCP47: Record<string, string> = {
  hi: 'hi-IN',
  te: 'te-IN',
  ta: 'ta-IN',
  mr: 'mr-IN',
  ml: 'ml-IN',
  kn: 'kn-IN',
  bn: 'bn-IN',
  gu: 'gu-IN',
};

export interface UseVoiceInputResult {
  isListening: boolean;
  transcript: string;
  error: string | null;
  start: () => Promise<void>;
  stop: () => void;
  reset: () => void;
  setTranscript: (text: string) => void;
  supported: boolean;
  /** Native SpeechRecognition API is absent in Firefox */
  browserSpeechSupported: boolean;
}

export const useVoiceInput = (): UseVoiceInputResult => {
  const [isListening, setIsListening] = useState(false);
  const [transcript, setTranscript] = useState('');
  const [error, setError] = useState<string | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const generationRef = useRef(0);

  const supported =
    typeof window !== 'undefined' &&
    'MediaRecorder' in window &&
    !!navigator.mediaDevices?.getUserMedia;

  const browserSpeechSupported =
    typeof window !== 'undefined' &&
    ('webkitSpeechRecognition' in window || 'SpeechRecognition' in window);

  const cleanup = useCallback(() => {
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    recorderRef.current = null;
    chunksRef.current = [];
  }, []);

  const stop = useCallback(() => {
    const rec = recorderRef.current;
    setIsListening(false);
    if (rec && rec.state !== 'inactive') {
      rec.stop();
    } else {
      // There is no recorder while getUserMedia is awaiting the browser's
      // permission prompt. Invalidate that request so a late grant cannot
      // start capture after the seeker has pressed Stop or closed the flow.
      if (!rec) generationRef.current += 1;
      cleanup();
    }
  }, [cleanup]);

  const getExtensionFromMimeType = (mimeType: string): string => {
    const map: Record<string, string> = {
      'audio/webm': 'webm',
      'audio/ogg': 'ogg',
      'audio/mp4': 'mp4',
      'audio/mpeg': 'mp3',
      'audio/wav': 'wav',
    };
    return map[mimeType] || 'webm';
  };

  const start = useCallback(async () => {
    setError(null);
    if (!supported) {
      setError('Voice input not supported');
      return;
    }
    const currentGen = ++generationRef.current;
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (generationRef.current !== currentGen) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      streamRef.current = stream;
      const recorder = new MediaRecorder(stream);
      chunksRef.current = [];
      recorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) chunksRef.current.push(e.data);
      };
      recorder.onstop = async () => {
        if (generationRef.current !== currentGen) {
          return;
        }
        const mimeType = recorder.mimeType || 'audio/webm';
        const extension = getExtensionFromMimeType(mimeType);
        const blob = new Blob([...chunksRef.current], { type: mimeType });
        const preferredLanguage = i18n.language?.split('-')[0] || 'en';
        const langTag = LANG_BCP47[preferredLanguage] || 'en-IN';
        const form = new FormData();
        form.append('file', blob, `voice.${extension}`);
        form.append('audio', blob, `voice.${extension}`);
        form.append('language_code', langTag);
        form.append('language', langTag);
        try {
          const endpointUrl = BACKEND_URL ? `${BACKEND_URL}/api/speech/stt` : '/api/speech/stt';
          const res = await fetch(endpointUrl, { method: 'POST', body: form });
          if (!res.ok) {
            setError('Transcription failed');
            return;
          }
          const data = (await res.json()) as { transcript?: string; text?: string };
          const recognized = data.transcript || data.text;
          if (recognized) {
            setTranscript((prev) => (prev ? `${prev} ${recognized}` : recognized));
          }
        } catch {
          setError('Transcription failed');
        } finally {
          cleanup();
        }
      };
      recorderRef.current = recorder;
      recorder.start();
      setIsListening(true);
    } catch {
      if (generationRef.current === currentGen) {
        setError('Microphone access denied');
        cleanup();
      }
    }
  }, [supported, cleanup]);

  useEffect(() => () => {
    generationRef.current += 1;
    cleanup();
  }, [cleanup]);

  const reset = useCallback(() => {
    setTranscript('');
    setError(null);
  }, []);

  return {
    isListening,
    transcript,
    error,
    start,
    stop,
    reset,
    setTranscript,
    supported,
    browserSpeechSupported,
  };
};
