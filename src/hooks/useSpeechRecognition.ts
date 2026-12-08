import { useState, useRef, useEffect, useCallback } from 'react';
import { LANGUAGES } from '@/components/chat/LanguageSelector';
import { supabase } from '@/integrations/supabase/client';
import { BACKEND_URL } from '@/lib/backendUrl';

// Build BCP-47 lookup from the canonical LANGUAGES list (22 Indic + English).
const languageCodeMap: Record<string, string> = LANGUAGES.reduce(
  (acc, l) => {
    acc[l.code] = l.bcp47;
    return acc;
  },
  {} as Record<string, string>,
);

interface SpeechRecognitionEvent {
  resultIndex: number;
  results: SpeechRecognitionResultList;
}

interface SpeechRecognitionErrorEvent {
  error: string;
  message: string;
}

interface SpeechRecognitionResult {
  isFinal: boolean;
  [index: number]: SpeechRecognitionAlternative;
}

interface SpeechRecognitionAlternative {
  transcript: string;
  confidence: number;
}

interface SpeechRecognitionResultList {
  length: number;
  item(index: number): SpeechRecognitionResult;
  [index: number]: SpeechRecognitionResult;
}

interface SpeechRecognitionInstance extends EventTarget {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  maxAlternatives: number;
  start: () => void;
  stop: () => void;
  abort: () => void;
  onresult: ((event: SpeechRecognitionEvent) => void) | null;
  onerror: ((event: SpeechRecognitionErrorEvent) => void) | null;
  onend: (() => void) | null;
  onstart: (() => void) | null;
}

declare global {
  interface Window {
    SpeechRecognition: new () => SpeechRecognitionInstance;
    webkitSpeechRecognition: new () => SpeechRecognitionInstance;
  }
}

interface UseSpeechRecognitionOptions {
  lang?: string;
  continuous?: boolean;
  onTranscript?: (transcript: string, isFinal: boolean) => void;
  onError?: (error: string) => void;
  useSarvam?: boolean;
  onLanguageDetected?: (lang: string) => void;
}

interface UseSpeechRecognitionReturn {
  transcript: string;
  interimTranscript: string;
  isListening: boolean;
  isTranscribing: boolean;
  isSupported: boolean;
  transportMode: 'streaming' | 'recording';
  error: string | null;
  startListening: () => void;
  stopListening: () => void;
  resetTranscript: () => void;
  clearError: () => void;
}

const FALLBACK_TO_RECORDING_ERRORS = new Set(['network', 'service-not-allowed', 'audio-capture']);

export const useSpeechRecognition = (
  options: UseSpeechRecognitionOptions = {}
): UseSpeechRecognitionReturn => {
  const {
    lang = 'en',
    continuous = true,
    onTranscript,
    onError,
    useSarvam = true,
    onLanguageDetected,
  } = options;

  const [transcript, setTranscript] = useState('');
  const [interimTranscript, setInterimTranscript] = useState('');
  const [isListening, setIsListening] = useState(false);
  const [isTranscribing, setIsTranscribing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isSupported, setIsSupported] = useState(false);
  const [transportMode, setTransportMode] = useState<'streaming' | 'recording'>(useSarvam ? 'recording' : 'streaming');

  // Native SpeechRecognition refs
  const recognitionRef = useRef<SpeechRecognitionInstance | null>(null);
  const isListeningRef = useRef(false);

  // Sarvam (MediaRecorder) refs
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const mediaStartGenerationRef = useRef(0);

  // Keep references updated to avoid closures issue
  const langRef = useRef(lang);
  const onTranscriptRef = useRef(onTranscript);
  const onErrorRef = useRef(onError);
  const onLanguageDetectedRef = useRef(onLanguageDetected);
  const useSarvamRef = useRef(useSarvam);

  useEffect(() => { langRef.current = lang; }, [lang]);
  useEffect(() => { onTranscriptRef.current = onTranscript; }, [onTranscript]);
  useEffect(() => { onErrorRef.current = onError; }, [onError]);
  useEffect(() => { onLanguageDetectedRef.current = onLanguageDetected; }, [onLanguageDetected]);
  useEffect(() => { useSarvamRef.current = useSarvam; }, [useSarvam]);

  useEffect(() => () => {
    // The recording-only branch of the support effect returns early, so keep
    // pending permission requests cancellable on unmount in both transports.
    mediaStartGenerationRef.current += 1;
  }, []);

  const startMediaRecorderRecording = useCallback(async () => {
    if (typeof navigator === 'undefined' || !navigator.mediaDevices || !window.MediaRecorder) {
      const msg = 'Audio recording is not supported in this browser';
      setError(msg);
      onErrorRef.current?.(msg);
      return;
    }

    const startGeneration = ++mediaStartGenerationRef.current;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (mediaStartGenerationRef.current !== startGeneration) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      streamRef.current = stream;
      chunksRef.current = [];

      const supportedMimeType = ['audio/webm', 'audio/mp4', 'audio/ogg'].find((type) =>
        typeof MediaRecorder.isTypeSupported === 'function' ? MediaRecorder.isTypeSupported(type) : false
      );
      const mediaRecorder = supportedMimeType
        ? new MediaRecorder(stream, { mimeType: supportedMimeType })
        : new MediaRecorder(stream);
      mediaRecorderRef.current = mediaRecorder;

      mediaRecorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) {
          chunksRef.current.push(e.data);
        }
      };

      mediaRecorder.onstop = async () => {
        const mimeType = mediaRecorder.mimeType || 'audio/webm';
        const recordedChunks = [...chunksRef.current];
        chunksRef.current = [];
        setIsListening(false);
        setIsTranscribing(true);

        const audioBlob = new Blob(recordedChunks, { type: mimeType });

        try {
          const formData = new FormData();
          formData.append('file', audioBlob, `audio.${mimeType.split('/')[1] || 'webm'}`);

          const targetLang = languageCodeMap[langRef.current] || 'en-IN';
          formData.append('language_code', targetLang);

          const { data: sessionData } = await supabase.auth.getSession();
          const token = sessionData?.session?.access_token;

          let text = '';
          let detectedLang = targetLang;
          let edgeSucceeded = false;

          if (token) {
            try {
              const { data, error: fnError } = await supabase.functions.invoke('sarvam-stt', {
                body: formData,
              });
              if (fnError) throw fnError;
              text = data?.transcript || '';
              detectedLang = data?.language_code || targetLang;
              edgeSucceeded = true;
            } catch (edgeErr) {
              console.warn('[STT] Edge function failed, trying backend STT endpoint fallback:', edgeErr);
            }
          }

          if (!edgeSucceeded) {
            const backendUrl = BACKEND_URL || '';
            const resp = await fetch(`${backendUrl}/api/speech/stt`, {
              method: 'POST',
              headers: token ? { Authorization: `Bearer ${token}` } : {},
              body: formData,
            });
            if (!resp.ok) {
              throw new Error(`STT service unavailable (HTTP ${resp.status})`);
            }
            const result = await resp.json();
            text = result?.transcript || '';
            detectedLang = result?.language_code || targetLang;
          }

          if (!text) {
            throw new Error('No speech detected. Please try again.');
          }

          setTranscript(text);
          onTranscriptRef.current?.(text, true);

          if (onLanguageDetectedRef.current && detectedLang) {
            onLanguageDetectedRef.current(detectedLang);
          }
        } catch (err) {
          const msg = (err as Error).message || 'Failed to process speech input';
          console.error('[STT] Error during processing:', msg);
          setError(msg);
          onErrorRef.current?.(msg);
        } finally {
          if (streamRef.current) {
            streamRef.current.getTracks().forEach((track) => track.stop());
            streamRef.current = null;
          }
          setIsListening(false);
          setIsTranscribing(false);
        }
      };

      mediaRecorder.start();
      setIsListening(true);
    } catch {
      if (mediaStartGenerationRef.current !== startGeneration) return;
      const msg = 'Microphone permission denied or microphone not found.';
      setError(msg);
      onErrorRef.current?.(msg);
      setIsListening(false);
      setIsTranscribing(false);
    }
  }, []);

  // Handle support check and native SpeechRecognition creation
  useEffect(() => {
    if (useSarvam) {
      setTransportMode('recording');
      const supported = !!(typeof navigator !== 'undefined' && navigator.mediaDevices && window.MediaRecorder);
      setIsSupported(supported);
      setError(supported ? null : 'Audio recording is not supported in this browser');
      return;
    }

    const SpeechRecognitionAPI =
      window.SpeechRecognition || window.webkitSpeechRecognition;

    if (!SpeechRecognitionAPI) {
      const mediaSupported = !!(typeof navigator !== 'undefined' && navigator.mediaDevices && window.MediaRecorder);
      if (mediaSupported) {
        useSarvamRef.current = true;
        setTransportMode('recording');
        setIsSupported(true);
        setError(null);
        return;
      }
      setIsSupported(false);
      setError('Speech recognition is not supported in this browser');
      return;
    }

    setTransportMode('streaming');
    setIsSupported(true);
    const recognition = new SpeechRecognitionAPI();

    recognition.continuous = continuous;
    recognition.interimResults = true;
    recognition.maxAlternatives = 1;
    recognition.lang = languageCodeMap[langRef.current] || 'en-US';

    recognition.onstart = () => {
      setIsListening(true);
      setError(null);
    };

    recognition.onresult = (event: SpeechRecognitionEvent) => {
      let interim = '';
      let final = '';

      for (let i = event.resultIndex; i < event.results.length; i++) {
        const result = event.results[i];
        if (result.isFinal) {
          final += result[0].transcript;
        } else {
          interim += result[0].transcript;
        }
      }

      if (final) {
        setTranscript((prev) => prev + final);
        onTranscriptRef.current?.(final, true);
      }

      setInterimTranscript(interim);
      if (interim) {
        onTranscriptRef.current?.(interim, false);
      }
    };

    recognition.onerror = (event: SpeechRecognitionErrorEvent) => {
      if (
        FALLBACK_TO_RECORDING_ERRORS.has(event.error) &&
        typeof navigator !== 'undefined' &&
        navigator.mediaDevices &&
        window.MediaRecorder
      ) {
        isListeningRef.current = false;
        recognition.onend = null;
        recognition.onerror = null;
        recognition.onresult = null;
        recognition.onstart = null;
        try {
          recognition.abort();
        } catch {
          // ignore abort failures
        }
        recognitionRef.current = null;
        useSarvamRef.current = true;
        setTransportMode('recording');
        setError(null);
        void startMediaRecorderRecording();
        return;
      }

      const errorMessages: Record<string, string> = {
        'not-allowed': 'Microphone access denied. Please enable microphone permissions.',
        'no-speech': 'No speech detected. Please try again.',
        'audio-capture': 'No microphone found. Please check your microphone.',
        'network': 'Network error occurred. Please check your connection.',
        'aborted': 'Recognition was stopped.',
        'service-not-allowed': 'Speech service not allowed.',
      };

      const errorMessage = errorMessages[event.error] || `Speech recognition error: ${event.error}`;
      setError(errorMessage);
      onErrorRef.current?.(errorMessage);
      setIsListening(false);
      isListeningRef.current = false;
    };

    recognition.onend = () => {
      setIsListening(false);
      if (isListeningRef.current) {
        try {
          recognition.lang = languageCodeMap[langRef.current] || 'en-US';
          recognition.start();
        } catch {
          // Ignore errors during restart
        }
      }
    };

    recognitionRef.current = recognition;

    return () => {
      // Clear the auto-restart flag first so an onend fired by abort() never
      // restarts recognition during/after cleanup. Also invalidate a pending
      // microphone permission request; getUserMedia may resolve after this
      // hook has unmounted.
      isListeningRef.current = false;
      mediaStartGenerationRef.current += 1;
      recognitionRef.current?.abort();
      recognitionRef.current = null;
    };
  }, [useSarvam, continuous, startMediaRecorderRecording]);

  const startListening = useCallback(async () => {
    setError(null);
    setTranscript('');
    setInterimTranscript('');

    if (useSarvamRef.current) {
      await startMediaRecorderRecording();
    } else {
      // Native SpeechRecognition flow
      if (!recognitionRef.current || !isSupported) {
        const msg = 'Speech recognition is not supported';
        setError(msg);
        onErrorRef.current?.(msg);
        return;
      }

      try {
        isListeningRef.current = true;
        recognitionRef.current.lang = languageCodeMap[langRef.current] || 'en-US';
        recognitionRef.current.start();
      } catch (err) {
        if ((err as Error).message?.includes('already started')) {
          recognitionRef.current.stop();
          setTimeout(() => {
            recognitionRef.current?.start();
          }, 100);
        } else if (typeof navigator !== 'undefined' && navigator.mediaDevices && window.MediaRecorder) {
          isListeningRef.current = false;
          useSarvamRef.current = true;
          setTransportMode('recording');
          await startMediaRecorderRecording();
        } else {
          const msg = 'Failed to start speech recognition';
          setError(msg);
          onErrorRef.current?.(msg);
          isListeningRef.current = false;
        }
      }
    }
  }, [isSupported, startMediaRecorderRecording]);

  const stopListening = useCallback(() => {
    if (useSarvamRef.current) {
      if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
        mediaRecorderRef.current.stop();
      } else {
        // getUserMedia can still be waiting on a permission prompt. Cancel
        // that pending start so a late grant never opens the microphone.
        mediaStartGenerationRef.current += 1;
        setIsListening(false);
        setIsTranscribing(false);
      }
    } else {
      isListeningRef.current = false;
      if (recognitionRef.current) {
        recognitionRef.current.stop();
      }
      setIsListening(false);
    }
  }, []);

  const resetTranscript = useCallback(() => {
    setTranscript('');
    setInterimTranscript('');
  }, []);

  const clearError = useCallback(() => {
    setError(null);
  }, []);

  // Auto-dismiss errors after 5 seconds
  useEffect(() => {
    if (error) {
      const timer = setTimeout(() => {
        setError(null);
      }, 5000);
      return () => clearTimeout(timer);
    }
  }, [error]);

  return {
    transcript,
    interimTranscript,
    isListening,
    isTranscribing,
    isSupported,
    transportMode,
    error,
    clearError,
    startListening,
    stopListening,
    resetTranscript,
  };
};
