# Profile and Chat reading / streaming repair

## Verified findings
- Real long-message sends tested at 390×844, 772×893 and 1280×1800: no horizontal overflow or JavaScript crashes.
- The fixed composer and cookie notice cover the bottom of error replies, including Retry. Message space reserves a fixed height, although the composer height changes.
- Tablet history occupies about 278px of a 772px screen, leaving a narrow conversation column.
- Incoming content repeatedly forces scrolling to the bottom. This pulls readers away from the beginning of long answers.
- Streaming is artificially paced at 36 characters/second with punctuation pauses, then flushed at completion: this can lag behind received text and abruptly dump the remainder. This is a code finding, not measured live streaming latency.
- Last change added generic follow-up buttons even when no contextual suggestions exist. These must not appear on crisis, error, abstention or welcome responses.
- Profile puts statistics, milestones, a preference wheel and discovery links before “Your next step” and recent activity. These compete with returning to a useful task.
- Real preview requests to anonymous-session and Chat streaming return HTTP 502. Signed-in Profile redirects to Auth; secure session creation is unavailable for this user-managed Supabase project. Neither successful teaching delivery nor signed-in Profile behavior is verified.

## Changes
1. **Reliable reading space** — measure the existing composer dock and reserve its actual height in the message scroller, including cookie notice and long drafts. Ensure Retry, last lines and sources remain scrollable above the dock.
2. **Readable streaming** — render received text in frame-batched updates rather than a slow synthetic typewriter. Preserve exact source text, metadata, final authoritative text, Stop and partial-output recovery. Cancel pending frame updates when a turn stops, completes or unmounts.
3. **Reader-controlled scrolling** — reveal the new answer’s beginning once; do not chase its ending as it grows beyond the viewport. Respect manual scrolling; keep the existing jump-to-latest control.
4. **Tablet sizing** — use a collapsed history default below desktop width when no preference was explicitly saved; preserve manual history toggling and mobile drawer behavior.
5. **Answer actions** — show contextual follow-ups only for eligible completed answers, not generic suggestions on unsupported responses. Preserve explicit Personalize, source and safety controls.
6. **Profile hierarchy** — lead with next step and recent activity, then compact practice statistics. Place milestones, preference detail and discovery content after those primary tasks; improve narrow-screen labels and wrapping without changing account data, practice arithmetic or consent.
7. **Professional email presentation** — review the existing Brevo confirmation, sender identity, subject, preheader, logo, typography, phone layout, plain-text alternative and one clear guide CTA. Keep teacher attribution source-linked; do not invent quotes or imply endorsement. Verify private unsubscribe links and suppression, with provider acceptance/delivery reported separately from human inbox receipt. Any new test resend requires explicit recipient/send authorization; no campaign or recurring sends.
8. **Cookie choices that reach their controls** — inspect existing tracking tags and hosted analytics settings, then trace Accept, Reject, dismissal, reload and cross-tab updates. The current banner visibly persists a local choice; that alone is not proof of tracking control. Connect confirmed missing consent signals using the existing banner and preserve its layout, stored choices and refusal semantics. Keep necessary hosting cookies working; provide permanent Cookie settings access and truthful, localized purpose wording.
9. **Notifications end to end** — audit web push, meditation reminders and native registration separately. Trace explicit opt-in → browser/OS permission → subscription/token save → authorized delivery → open destination, plus denied permission, unsupported devices and unsubscribe. An enabled toggle or granted permission is not delivery evidence. Fix verified wiring gaps without automatic prompts or fabricated successful subscriptions; real native/device delivery remains unverified if those devices or credentials are unavailable.
10. **Teaching and privacy transparency** — make recorded teacher excerpts, their attribution and source distinct from assistant-authored personalization. Clearly explain what is saved, what consent controls, how to change those choices, and what an unavailable service means. Preserve safety links and honest abstention; avoid affiliation, clinical benefit and “everything ready” claims without supporting evidence.

## Verification
- Focused regression tests for frame updates, cancellation, reader scrolling, dock height reservation and follow-up eligibility.
- Existing Chat and Profile-related tests, with at most two workers.
- Browser checks at phone, tablet and desktop: long draft, send, error → Retry, cookie notice visible/closed, sidebar toggle, scroll up during incoming text, Stop and completion.
- Use explicitly isolated simulated streaming to verify visual behavior while the real preview service is unavailable; report simulations separately from real request outcomes.
- Do not claim signed-in Profile is end-to-end verified without a real authenticated session.
- Render the revised email for phone and desktop and check source/guide links and private unsubscribe behavior. Inspect Brevo delivery evidence read-only; separate provider delivery from inbox receipt.
- Test cookie choices and emitted consent signals independently, including reload and cross-tab changes; confirm hosted analytics settings before describing tracking.
- Test notification denied/unsupported/granted states and opt-out with isolated fixtures, then confirm real subscription and delivery only where an authorized runtime is available. Mark mocked browser permissions and native-device checks separately.

## Boundaries
No Railway activation, corpus changes, new generated teacher prose, weakened consent or bypass of verification/authentication. Only consent/notification repairs described above; no unrelated privacy changes. Email sender deployment, live notification sends and test email resends need authorization before execution; no recurring campaign. Live teaching verification waits on a reachable authorized runtime; signed-in Profile verification waits on an available secure session.

## Research
NN/g recommends progressive disclosure, contextual prompt buttons and avoiding forced scrolling to response ends:
https://www.nngroup.com/articles/ai-chatbots-design-guidelines/
https://www.nngroup.com/articles/prompt-controls-genai/

## Technical approach
Reuse ChatInterface refs, existing message wrappers, ResizeObserver and requestAnimationFrame. No new streaming engine or dependencies. Reorder existing Profile sections; retain their data readers and callbacks. Persist no new user data.
Reuse the existing Brevo template and subscription queue, cookie banner, web-push hook, reminder hook and native push manager. Keep cookie purposes independent and notification consent separate from memory consent; preserve existing subscription ownership and suppression checks.
