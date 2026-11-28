# Editorial Multi-Clip Rendering & Voice/Mobile Acceptance Handoff (2026-11-27)

- **Shared integration starting commit:** `c667beec2` (`codex/evidence-platform-integration`, dirty working tree preserved read-only)
- **Isolated working copy:** `/private/tmp/askmukthiguru-editorial-voice-20261127` (branch `antigravity/multi-clip-voice-20261127`, snapshot commit `c9eb81398`)

## Workstream A: Subtitle, Accessibility, and Artifact Retention Requirements

1. **Subtitle rendering contract (not yet present):**
   - `backend/services/video_composition.py` and `backend/services/editorial/media_render.py` currently have no subtitle/SRT/WebVTT rendering contract (`youtube_transcript/downloader.py` only fetches `.vtt` tracks at ingest).
   - Required before public editorial video release:
     - Derive verbatim cue timelines from `editorial_media_job_segments` (`output_start_ms`, `output_end_ms`) and exact canonical passage text (`canonical_evidence.original_text`) or word-aligned ASR timestamps.
     - Use the cumulative output offsets. The renderer now uses fades beside each cut and concatenates audio and video together, preserving the timeline.
     - Render both selectable WebVTT/SRT sidecar tracks (authenticated via the same `preview_grant_ref` gate as the MP4) and/or burned-in captions using FFmpeg `subtitles` / `mov_text` after human caption review.
2. **Accessibility requirements:**
   - Captions/subtitles toggle in Workbench preview player and public video player, speaker attribution labels per segment transition, keyboard-operable playback/scrubbing, and screen-reader announcements for multi-speaker transitions.
3. **Retention & lifecycle requirements:**
   - Define TTL/GC policy for rendered MP4 files under `EDITORIAL_MEDIA_ROOT/artifacts/<job_id>/<token>.mp4` once a job is `invalidated`, `failed`, or superseded by a newer script revision.
   - Add an automated reaper that removes orphaned artifact files whose job state is `invalidated`/`failed` or whose `source_releases.withdrawn_at` is set (currently artifact access fails closed with HTTP `422`, while the underlying MP4 bytes remain on disk until cleaned up).

## Workstream B: Physical-Device Acceptance Matrix (iOS Safari & Android Chrome)

| Case | Transport / Surface | iOS Safari (Physical Device) | Android Chrome (Physical Device) | Automated Emulation / Unit Coverage |
|---|---|---|---|---|
| Microphone permission denial & recovery to text | `useSpeechRecognition`, `useVoiceInput`, `useVoiceConversation` | `PENDING_DEVICE` (verify Safari and the Capacitor shell on a physical iPhone) | `PENDING_DEVICE` (verify Chrome and the Capacitor shell on a physical Android device) | Covered via `getUserMedia` `NotAllowedError` mock in `Mobile Safari`, `Mobile Chrome`, `chromium` (`voice-mobile-acceptance.spec.ts`) & `voiceMobileAcceptance.test.tsx` |
| Live audio capture & Sarvam `/api/speech/stt` round-trip | `MediaRecorder` (`audio/mp4` on iOS, `audio/webm` on Android) | `PENDING_DEVICE` (`audio/mp4` container upload + real mic capture) | `PENDING_DEVICE` (`audio/webm` opus upload + real mic capture) | Simulated `MediaRecorder`; real `/api/speech/stt` not called in frontend E2E |
| Playback cancellation & hardware AEC barge-in | `useTextToSpeech` + `VoiceModeModal` | `PENDING_DEVICE` (iOS speaker/earpiece routing & user-gesture autoplay unlock) | `PENDING_DEVICE` (Android audio focus & AEC barge-in energy gate) | Covered with stubbed `speechSynthesis` (`speakCalls >= 1`, `cancelCalls >= 1`) & `useTextToSpeech.stop()` abort test |
| Source navigation (`Sources` sheet & clip modal) | `ConversationSourcesPanel` + YouTube embed modal | `PENDING_DEVICE` (real YouTube iframe playback on iOS) | `PENDING_DEVICE` (real YouTube iframe playback on Android) | Covered on `Mobile Safari` & `Mobile Chrome` (`answer #1` jump, clip dialog keyboard focus) |
| Soft-keyboard & `visualViewport` composer layout | `ChatComposer` + `mobile-chat-ux.css` | `PENDING_DEVICE` (real iOS software keyboard + `safe-area-inset-bottom`) | `PENDING_DEVICE` (real Android IME resize + `100dvh`) | Emulated reduced-height viewport (`height: 420`) + `scrollWidth <= innerWidth` + `>=44px` touch targets |
| Interrupted SSE stream & recovery | `ChatInterface` abort + next turn | `PENDING_DEVICE` (cellular/Wi-Fi handoff mid-SSE) | `PENDING_DEVICE` (cellular/Wi-Fi handoff mid-SSE) | Covered via aborted `/api/chat/stream` route & next-turn recovery across all 3 browsers |
| Localized voice & consent UI (`hi`, `kn`, `ml`, `mr`, `ta`, `te`) | `src/locales/*.json` + `i18next` | `PENDING_NATIVE_REVIEW` (native-speaker & safety translation sign-off) | `PENDING_NATIVE_REVIEW` (native-speaker & safety translation sign-off) | Key/placeholder parity across all 7 locales + live Hindi UI check in Playwright |
