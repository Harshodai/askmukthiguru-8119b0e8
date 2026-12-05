# AskMukthiGuru Profile & Chat Reading/Streaming Repair Handoff — 2026-12-05

- **Isolated Development Workspace:** `/Users/harshodaikolluru/Public/askmukthiguru-antigravity-parallel`
- **Feature Branch & Final Code Commit:** `ag/profile-chat-reading-repair` at `e8dc07f944b04b851ce54926371b8b2b5d535943` (branched from `297dd2a9abc1872fccc588b0cc61c034f3420d16`)
- **Integrated Branch & Merge Commit:** `codex/first-person-delivery-withdrawal` at `a53dd448e` (`Merge branch 'ag/profile-chat-reading-repair' into codex/first-person-delivery-withdrawal`, clean `--no-ff` merge via `ort`, `0` dirty files in `/Users/harshodaikolluru/Public/askmukthiguru-8119b0e8`; no remote push performed)
- **Plan Record (local gitignored):** `.claude/tasks/2026-12-05-profile-chat-reading-streaming-repair.md`

---

## 1. Delivered Changes Across the 10 Repair Items (45 files, +5,339 / -701)

### Workstream A — Chat Reading Space, Frame-Batched Streaming, Scroll Control, Tablet Sidebar & Follow-Up Eligibility
- **`src/lib/streaming/FrameBatchedStreamBuffer.ts`**: New frame-batched SSE text accumulator replacing synthetic 36 chars/sec pacing in `ChatInterface`; flushes at most once per `requestAnimationFrame` (`flushFinal` for authoritative completion, `cancel` for Stop/abort/error/unmount). *(Note: `FluidTokenPacer.ts` remains intact and covered by `src/test/streaming.test.ts`.)*
- **`src/lib/chat/scrollControl.ts`**: Pure scroll geometry helpers — `computeComposerReservePx`, `computeScrollFabBottomPx`, `isScrollerNearBottom`, and `computeRevealAnswerScrollTop`.
- **`src/lib/chat/followUpEligibility.ts`**: Pure follow-up gate `getEligibleFollowUpSuggestions` plus shared classifiers (`isCrisisAnswer`, `isGreetingOrConversationalMessage`, `isServiceUnavailableMethod`, `isFirstPersonAbstainMessage`). Returns `[]` unless `followUpSuggestions` has non-empty backend suggestions and the turn is a completed eligible reply (excludes welcome, `error`, `blocked`, `_Stopped by you._`, `safety_redirect`, `abstained`, `system_error`, crisis, and service-unavailable responses).
- **`src/components/chat/ChatInterface.tsx`**:
  - Measures `[data-testid="chat-composer-dock"]` height via `ResizeObserver`, `window.resize`, `askmukthiguru:cookie_consent_changed`, `askmukthiguru:consent-updated`, and `MutationObserver` on `document.documentElement` style (`--cookie-banner-h`) to reserve `composerReservePx` (`>= 160px`) dynamically on the message scroller and position `ScrollToBottomFab`.
  - Switched streaming to `FrameBatchedStreamBuffer` with cancellation in `handleStopGeneration`, catch-abort, `finally`, and unmount cleanup.
  - Removed forced `scrollTop = scrollHeight` from `ResizeObserver` and streaming frame callbacks; reveals each new answer's start once keyed on `deferredStreamingContent`, detects manual upward scroll (`userScrolledUpRef`), keeps `ScrollToBottomFab` (`Latest`) updated on overflow growth, and resets scroll/reveal refs on `handleNewConversation` and `handleNewIncognitoConversation`.
- **`src/components/chat/DesktopSidebar.tsx`**: Added `DESKTOP_SIDEBAR_BREAKPOINT_PX = 1024` and `readDefaultSidebarCollapsed()`; defaults collapsed (`56px`, `aria-expanded="false"`) below desktop width (`772px` tablet) when no `localStorage` preference is saved, updates on resize while unset, and preserves explicit user toggle persistence.
- **`src/components/common/ui/FloatingActionButton.tsx` & `src/components/chat/ScrollToBottomFab.tsx`**: Added `style` / `bottomPx` prop so `ScrollToBottomFab` stays clear of expanded composer/cookie docks.
- **`src/components/chat/ChatMessage.tsx`**: Switched follow-ups to `getEligibleFollowUpSuggestions(message, Boolean(isStreaming))` (no generic fallback chips); unwrapped `Tune this wisdom to your life` so it no longer truncates to `Tune th...` on `772px` tablet; added `chat.personalization.assistantDistinction` under `[data-testid="personalization-provenance"]`.

### Workstream B — Profile Hierarchy & Notifications End to End
- **`src/components/profile/JourneyOverview.tsx`, `ProfilePage.tsx`, `ProfileStatTiles.tsx`, `StreakMilestoneCard.tsx`, `FamiliarityProgressWheel.tsx`**: Reordered Journey tab to lead with **Your next step** -> local-vs-cloud + verbatim-quote privacy summary -> **Recent activity** -> compact **Practice summary** -> milestones (`grid-cols-2 sm:grid-cols-3 lg:grid-cols-6`), familiarity wheel, and discovery links; improved narrow-screen (`390px` / `772px`) tab grid (`grid-cols-2 sm:grid-cols-4`) and label wrapping without changing stats arithmetic or consent rules.
- **`src/components/profile/settings/PreferencesCard.tsx`**: Fixed `if (!ok)` bug on string `NotificationPermission` (`permission !== 'granted'`); separated **In-tab meditation reminders** from **Background Web Push (daily teachings)** (`useWebPush`) and **Device push notifications** (`PushNotificationsManager`), reading `webPush.getLastError()` synchronously after `await subscribe()`.
- **`src/hooks/useWebPush.ts`**: Checks `VITE_VAPID_PUBLIC_KEY` and `supabase.auth.getSession()` before `pushManager.subscribe`, rolls back browser subscription on Supabase `upsert` error (`subscription_save_failed`), exposes `getLastError()`, never reports `subscribed: true` when denied or missing VAPID, and still calls `sub.unsubscribe()` when signed out while scoping authenticated `DELETE` to `user_id` + `endpoint`.
- **`src/components/common/PushNotificationsManager.tsx` & `PushPermissionPrompt.tsx` & `src/hooks/useMeditationReminder.ts`**:
  - Removed automatic `PushNotifications.requestPermissions()` on mount (`PushNotificationsManager`); persists `mg_push_native_opt_out` (`PUSH_NATIVE_OPT_OUT_KEY`) in `unregisterNativePush()` so `setup()` does not immediately re-register on `NATIVE_PUSH_CHANGED_EVENT` or remount when OS permission stays `'granted'`, clears it only on explicit `requestNativePushOptIn()`, and tracks token+user so token refreshes sync reliably.
  - Gated `PushPermissionPrompt` behind `vapidConfigured` and guarded `Notification` API existence + SPA `history.pushState` navigation in `useMeditationReminder`.

### Workstream C — Email Presentation, Cookie Signals, Privacy/Trust & Locales
- **`supabase/functions/launch-signup/email.ts`**: Kept `SIGNUP_SOURCES`, `validSignup`, and `unsubscribeLink(email, token)` contract; rebuilt `confirmationContent(link)` with `icon-192.png` (`64×64`), single-column `max-width:560px` card, ZWNJ/nbsp-padded preheader, single guide CTA (`/guides/ai-spiritual-companion`), `/trust` source link, non-affiliation & non-medical boundaries, `12 months` retention disclosure, HTML-escaped `#email=...&token=...` unsubscribe link, and matching `textContent`. No live emails sent.
- **`public/theme-init.js`, `src/lib/cookieConsent.ts`, `CookieConsentBanner.tsx`, `src/lib/webVitals.ts`, `src/lib/sentry.ts`, `src/main.tsx`**:
  - Pre-seeded Consent Mode v2 defaults synchronously in `theme-init.js` before deferred scripts (`/ __l5e/events`), honoring `navigator.globalPrivacyControl === true` as `denied`.
  - Centralized Accept/Reject/Dismiss/cross-tab `storage`/reopen signal management in `cookieConsent.ts`; gated Web Vitals and Sentry replay/tracing/breadcrumbs behind `isAnalyticsConsentGranted()`; replaced inaccurate `"No third-party trackers."` banner copy; updated `src/test/sentry-init.test.ts` to assert consent gating alongside DSN+PROD gates.
- **`src/components/landing/Footer.tsx`, `src/components/profile/settings/AccountDataCard.tsx`, `src/components/profile/MemoryManager.tsx`, `src/pages/PrivacyPage.tsx`, `src/pages/TrustPage.tsx`**: Exposed persistent `Cookie settings` controls on web surfaces (hidden on Capacitor native in `AccountDataCard`), live consent status/GPC state on `/privacy`, excerpt-vs-assistant & unavailable-service honesty on `/trust` and `/privacy`, and local-vs-cloud saving transparency across `MemoryManager` and `ProfilePage`.
- **`src/locales/{en,hi,kn,ml,mr,ta,te}.json`, `scripts/i18n/source-hashes.json`, `docs/i18n/SAFETY_MACHINE_TRANSLATED.md`**: Added and translated 89 keys (plus updated `common.cookiesConsent`) across all 7 locales with placeholder parity and refreshed source hashes via `npm run i18n:sync -- --bootstrap`.

---

## 2. Independent Whole-Diff Review (`f471037a`) & Fixes Applied Prior to Commit

1. **[HIGH] Native opt-out re-registration loop (`PushNotificationsManager.tsx`)** — `unregisterNativePush()` emitted `NATIVE_PUSH_CHANGED_EVENT`, triggering `setup()` which saw OS `receive === 'granted'` and immediately re-registered. **Fixed** with `PUSH_NATIVE_OPT_OUT_KEY` (`mg_push_native_opt_out`) + mounted `<PushNotificationsManager />` regression test.
2. **[MEDIUM] Stale closure on `webPush.error` (`PreferencesCard.tsx` / `useWebPush.ts`)** — `handleEnableWebPush` read pre-await `webPush.error` on first failure. **Fixed** with `getLastError()` ref in `useWebPush` + test.
3. **[MEDIUM] Signed-out Web Push `unsubscribe()` blocked on RLS `DELETE` (`useWebPush.ts`)** — Now calls `sub.unsubscribe()` even when `session` is `null`, while scoping authenticated `DELETE` to `user_id` + `endpoint` + test.
4. **[LOW] Silent no-op `Cookie settings` on Capacitor native (`AccountDataCard.tsx`)** — Hidden when `Capacitor.isNativePlatform()` is true.
5. **[LOW] One-frame answer-start reveal lag & missing reset on new chat (`ChatInterface.tsx`)** — Reveal `useEffect` aligned to `deferredStreamingContent` matching `<MessageList />`; reveal refs reset in `handleNewConversation` and `handleNewIncognitoConversation`.
6. **[LOW] Missing `vapidConfigured` guard (`PushPermissionPrompt.tsx`)** — Gated behind `vapidConfigured` so missing VAPID config never prompts cleanly.

---

## 3. Verified Checks & Visual Screenshots

### Post-Merge Checks on `codex/first-person-delivery-withdrawal` (`a53dd448e`)
- `npm run typecheck`: **0 errors**
- `npm run i18n:check`: **2,554 keys in sync across 6 locales**
- `npx vitest run --maxWorkers=2` (12 repair & regression files): **12 passed (`12` files), 142 passed (`142` tests)** (`chatReadingStreamingRepair.test.tsx`, `chatInterfaceRepairIntegration.test.tsx`, `cookieConsentSignals.test.tsx`, `emailPresentation.test.ts`, `profileHierarchyAndNotifications.test.tsx`, `sentry-init.test.ts`, `CookieConsentBanner.test.tsx`, `ProfileJourney.test.tsx`, `ChatInterface.test.tsx`, `ChatMessage.test.tsx`, `launchEmailDelivery.test.ts`, `voiceMobileAcceptance.test.tsx`)
- `deno check --no-lock` (`supabase/functions/launch-signup/{email.ts,index.ts}`) + `deno test --no-lock --no-check --allow-env --allow-net supabase/functions/`: **25 passed, 0 failed**
- Backend pytest (`backend/tests/test_repo_layout.py tests/test_push_service.py tests/test_launch_updates_dpdp_migration_contract.py`): **26 passed**

### Pre-Merge Full Suite & Headless Chromium Verification on Final Commit Tree (`e8dc07f94`)
- `npm run build` (`vite build && node scripts/prerender-seo.mjs`): **passed** (28 routes)
- `eslint` across 34 modified/new JS/TS files: **0 errors**, 23 pre-existing warnings
- Full `npx vitest run --maxWorkers=2`: **237 passed | 1 skipped (`238` files), 1,504 passed | 6 skipped (`1,510` tests)** (`src/admin/lib/mockData.test.ts` skipped)
- Headless Playwright (`vite preview`, `/Users/harshodaikolluru/.gemini/antigravity/brain/4c38ee08-9170-4e98-ab36-ceefef821036/screenshots/`):
  - `01-phone-error-retry-cookie-clearance.png` & `02-phone-long-draft-dock-growth.png` (`390×844`, mocked 502 `/api/chat`): `overflowX: 0`, `Retry` (`368.875px`) above dock (`427px`) with cookie banner (`198px`).
  - `03-tablet-collapsed-and-stream-top.png` (`772×893`, mocked SSE): `56px` collapsed sidebar, `scrollTop: 0` across 16 paragraphs, `Latest` FAB visible, `Tune this wisdom to your life` unwrapped cleanly.
  - `04-desktop-grounded-vs-personalize.png` (`1280×1800`, mocked SSE): `280px` sidebar, contextual chips on Turn 1 (`1`), zero generic/fallback chips on Turn 2 abstain (`0`).
  - `05-cookie-settings-and-signals.png` (`1280×900`, `/privacy`): `denied` default -> Reject `denied` -> Reopen -> Accept `granted`.
  - `06-profile-or-auth-phone-390.png` (unauthenticated `/profile` redirect to `/auth`; external Google GSI script threw origin error `Ya` on `127.0.0.1:4179`), `06b-profile-hierarchy-phone-390.png`, `06c-profile-notifications-phone-390.png` (isolated Supabase auth/REST mock on `/profile` `390×844`: `Your next step` < `Recent activity` < `Practice summary` < `Milestones`, `overflowX: 0`, denied notifications keeps `aria-checked="false"`).
  - `07-brevo-email-desktop.png` (`800×900`) & `08-brevo-email-phone.png` (`390×844`): `overflowX: 0`, PNG logo loaded, fragment unsubscribe URL verified.

### External / Unverified Boundaries (Do Not Overstate)
- Live signed-in Profile auth and RLS persistence against user-managed Supabase project `ozmjeuqbholoxypfxixb` remain unverified (session creation unavailable; layout/settings verification used an isolated Playwright mock).
- Live streaming against `api.askmukthiguru.com` remains unverified locally (`api.askmukthiguru.com` DNS lookup returned `502` on preview routes, while Railway `askmukthiguru-8119b0e8-production.up.railway.app/api/healthz` returned `200`).
- Real Brevo email inbox receipt and real browser/FCM/APNs background push delivery remain unverified (`VITE_VAPID_PUBLIC_KEY` and push server credentials are unset; no live email sends or push campaigns were triggered).

---

## 4. Lessons Added to `lessons.md`
- `L-PUSH-NATIVE-OPT-OUT-REREGISTER-1`
- `L-WEB-PUSH-STALE-CLOSURE-AND-SIGNED-OUT-UNSUB-1`
- `L-CONSENT-MODE-DEFAULTS-BEFORE-TAG-1`
- `L-STREAM-READER-SCROLL-AND-REVEAL-DEFERRED-1`
- `L-FOLLOWUP-ELIGIBILITY-NO-GENERIC-FALLBACK-1`
