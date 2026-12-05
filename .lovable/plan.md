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

## Verification
- Focused regression tests for frame updates, cancellation, reader scrolling, dock height reservation and follow-up eligibility.
- Existing Chat and Profile-related tests, with at most two workers.
- Browser checks at phone, tablet and desktop: long draft, send, error → Retry, cookie notice visible/closed, sidebar toggle, scroll up during incoming text, Stop and completion.
- Use explicitly isolated simulated streaming to verify visual behavior while the real preview service is unavailable; report simulations separately from real request outcomes.
- Do not claim signed-in Profile is end-to-end verified without a real authenticated session.

## Boundaries
No Railway activation, deployment, corpus changes, new generated teacher prose, privacy changes or bypass of verification/authentication. Live teaching verification waits on a reachable authorized runtime; signed-in Profile verification waits on an available secure session.

## Research
NN/g recommends progressive disclosure, contextual prompt buttons and avoiding forced scrolling to response ends:
https://www.nngroup.com/articles/ai-chatbots-design-guidelines/
https://www.nngroup.com/articles/prompt-controls-genai/

## Technical approach
Reuse ChatInterface refs, existing message wrappers, ResizeObserver and requestAnimationFrame. No new streaming engine or dependencies. Reorder existing Profile sections; retain their data readers and callbacks. Persist no new user data.
