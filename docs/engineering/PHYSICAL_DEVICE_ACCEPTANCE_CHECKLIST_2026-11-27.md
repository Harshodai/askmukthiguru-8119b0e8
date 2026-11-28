# Physical-Device Voice, Mobile & Caption Acceptance Checklist (2026-11-27)

Status key:
- `EMULATED_PASS` — verified in Playwright / Vitest with simulated speech hardware or local test routes
- `PENDING_DEVICE` — requires real iOS Safari / Android Chrome hardware verification
- `PENDING_REVIEW` — requires native-speaker or clinical safety review

## Baseline Reference
- Isolated Playwright baseline: `tests/e2e/voice-mobile-acceptance.spec.ts` (`chromium`, `Mobile Chrome` / Pixel 5, `Mobile Safari` / iPhone 12)
- Previous handoff: `docs/engineering/EDITORIAL_MULTICLIP_AND_VOICE_ACCEPTANCE_HANDOFF_2026-11-27.md`
- Backend speech contract: `backend/app/api/speech.py` (`audio/mp4`, `audio/webm`, `audio/ogg`, `audio/wav`, `audio/x-m4a`, `audio/mpeg`, 25 MB cap)
- Info.plist / AndroidManifest permissions: `ios/App/App/Info.plist`, `android/app/src/main/AndroidManifest.xml`

## Physical-Device Execution Matrix

| Case | iOS Safari (Physical iPhone) | Android Chrome (Physical Android) | Current Automated Coverage |
|---|---|---|---|
| 1. Microphone permission prompt & denial recovery | `PENDING_DEVICE`: Deny mic at Safari site prompt and re-test after Settings -> Safari -> Microphone toggle; confirm `useSpeechRecognition` & `VoiceModeModal` surface denial without stuck spinner. | `PENDING_DEVICE`: Deny mic at Chrome site permission sheet and re-test via Site Settings; confirm `aria-pressed="false"` and clean error dismissal. | `EMULATED_PASS`: `NotAllowedError` mock in `voice-mobile-acceptance.spec.ts` & `voiceMobileAcceptance.test.tsx` |
| 2. Live STT & TTS with real recording format | `PENDING_DEVICE`: Verify `MediaRecorder` records `audio/mp4` (AAC), `/api/speech/stt` strips `;codecs=...` parameters cleanly, and `/api/speech/tts` unlocks audio playback inside user gesture. | `PENDING_DEVICE`: Verify `MediaRecorder` records `audio/webm` (`audio/webm;codecs=opus`), `/api/speech/stt` transcribes live audio, and TTS plays through device speaker/Bluetooth. | `EMULATED_PASS`: MIME fallback & header preservation unit-tested; no paid Sarvam calls run in CI/E2E |
| 3. Playback interruption & hardware AEC barge-in | `PENDING_DEVICE`: Trigger Read aloud / Voice Mode TTS and speak mid-sentence or tap `Stop reading` / `Interrupt`; verify Safari audio session stops cleanly and AirPods/Bluetooth HFP routing recovers. | `PENDING_DEVICE`: Trigger TTS and speak mid-sentence (hardware AEC + energy gate) or tap `Interrupt`; verify Android audio focus yields cleanly without feedback loop. | `EMULATED_PASS`: Stubbed `speechSynthesis` (`speakCalls >= 1`, `cancelCalls >= 1`) & `useTextToSpeech.stop()` abort test |
| 4. Fallback to text input | `PENDING_DEVICE`: After mic denial or `voice_input=unavailable`, submit typed inquiry and confirm `ChatComposer` sends normally. | `PENDING_DEVICE`: After mic denial or `voice_input=unavailable`, submit typed inquiry via IME Enter/Send button. | `EMULATED_PASS`: `voice-mobile-acceptance.spec.ts` & `voiceMobileAcceptance.test.tsx` |
| 5. Soft-keyboard & `visualViewport` resizing | `PENDING_DEVICE`: Open iOS software keyboard in portrait & landscape; confirm composer stays visible above keyboard, `safe-area-inset-bottom` clears home indicator, and no horizontal overflow occurs. | `PENDING_DEVICE`: Open Gboard / Samsung IME with predictive bar; confirm `100dvh` resize keeps composer and Send button reachable without clipping. | `EMULATED_PASS`: Reduced-height viewport (`height: 420`), `scrollWidth <= innerWidth`, `>=44px` touch targets |
| 6. Background & foreground recovery | `PENDING_DEVICE`: Switch apps or lock screen during active recording, TTS playback, or streaming SSE; return to Safari/Capacitor and confirm clean recovery on next turn. | `PENDING_DEVICE`: Background Chrome or switch apps mid-stream/mid-TTS; resume tab and confirm `visibilitychange` recovery and next-turn chat/voice works. | `EMULATED_PASS`: `visibilitychange` (`hidden` -> `visible`) + aborted SSE recovery in `voice-mobile-acceptance.spec.ts` |
| 7. Caption playback & accessibility | `PENDING_DEVICE`: Open direct video clip modal and Workbench preview player on iOS Safari; verify native inline/fullscreen CC toggle displays WebVTT cues synced to `#t=` / output timestamps. | `PENDING_DEVICE`: Open direct video clip modal and Workbench preview player on Android Chrome; verify `<track kind="captions">` renders cues, CC toggle works, and TalkBack announces segment changes. | `EMULATED_PASS`: Direct video `<track kind="captions">` VTT blob check across `chromium`, `Mobile Chrome`, `Mobile Safari` + `EditorialRenderPlayer.test.tsx` |
| 8. Native-speaker & clinical safety review | `PENDING_REVIEW`: Native-speaker sign-off across `hi`, `kn`, `ml`, `mr`, `ta`, `te` and clinical distress review remain open. | `PENDING_REVIEW`: Native-speaker sign-off across `hi`, `kn`, `ml`, `mr`, `ta`, `te` and clinical distress review remain open. | Locale key & placeholder parity verified across 7 locales (`npm run i18n:check`) |
