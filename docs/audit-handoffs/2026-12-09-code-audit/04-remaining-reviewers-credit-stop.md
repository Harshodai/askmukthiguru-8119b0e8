# Remaining reviewers — continuation pack

## Parent workflow state

Parent workflow `59d7c0d7973d` stopped with `creditNotEnough`. Three reviewers completed; seven reviewer children failed before returning audit output. No result exists for these seven, so they must not be marked PARTIAL or NOT_DONE based on missing output. Their status is **NOT_EXECUTED — CREDIT BLOCKED**.

Failed children: `a3` through `a9`.

## Exact common input prompt

> You are an independent ruthless repository auditor. Work only on the named workstream and scope. Repository root: `/Users/harshodaikolluru/Public/askmukthiguru-8119b0e8`. Attached specification: `/Users/harshodaikolluru/Downloads/Pasted markdown(5).md`. Read relevant checklist lines yourself. Ignore Markdown status files as evidence. Use executable code, SQL, config, imports, route wiring, data fixtures and freshly executed safe checks. Do not modify tracked files, deploy or mutate external services. Do not call a feature done because a class or test exists. Classify DONE only when implementation is reachable and evidence supports it; PARTIAL when integration or evidence is missing; NOT_DONE when absent or contradicted. Return exact file:line or command evidence, root causes, owner or human blockers, and commands actually run. Return valid JSON with workstream, overall, done, partial, not_done, blockers, evidence, commands and confidence.

## Reviewer 04 — Ingestion

Scope: Audit sections 7 and 26.4. Inventory connectors and common contracts, authorization, hashing and versions, ASR, alignment, diarization, speaker verification, chunking, idempotency, retry, DLQ, replay, reconciliation and downstream writes.

## Reviewer 05 — Second brain

Scope: Audit sections 8, 13.3, 14.3, 21.3 and 26.5. Trace memory, consent, retention, export, delete, incognito, tenant isolation and comprehension recovery into actual chat.

## Reviewer 06 — Editorial intelligence

Scope: Audit sections 9 and 26.6. Inspect API, services, database persistence, workflow transitions, dossier fields, evidence-backed claims, fact checking, reviewer identity, revisions, export and multi-worker behavior.

## Reviewer 07 — Media

Scope: Audit sections 10, 11.3, 12 and 26.7. Inspect clip selection, pedagogical sequencing, rights, speaker and timestamp checks, async jobs, restart, FFmpeg, subtitles, storage, auth and audit history.

## Reviewer 08 — Frontend and mobile

Scope: Audit sections 11, 12B, 17.1-17.3 and 26.7. Inspect React routes, backend contracts, streaming, citations, abstention labels, language behavior, consent, accessibility, Capacitor Android and iOS and builds.

## Reviewer 09 — Safety and evaluation

Scope: Audit sections 13-15, 17, 19-20, 26.8-26.9 and 27.4-27.6. Inspect guardrails, crisis behavior, prompt injection, evaluation acceptance, CI, security scans, observability, SLOs, cost, backup and release gates.

## Reviewer 10 — Cross-system integration

Scope: Audit sections 2, 3, 16-18 and 21-28. Compare imports, config, env, migrations, compose, CI and user-facing route wiring against final completion criteria. Find contradictions, stale claims and missing runtime edges.

## Continuation procedure

Run one reviewer at a time in a fresh account/session if credit is constrained. Save its result immediately to `docs/audit-handoffs/2026-12-09-code-audit/05-<workstream>.md`, including this exact prompt, the reviewer’s actual commands and reads, returned JSON, completion status, and any truncation limitation. Do not rerun reviewers 01–03 unless their full payload is specifically needed.
