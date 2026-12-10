# Code audit handoffs — 2026-12-09

Purpose: preserve independent reviewer results so the audit can continue in another Manus account or session without rerunning completed work.

## Audit rule

Status is determined from executable code, SQL, configuration, imports, route reachability, runtime traces, data fixtures, and freshly executed safe commands. Repository Markdown is context only, not proof of completion.

## Required opening prompt for any continuation

Before searching or spawning reviewers, state:

1. What exact checklist claims need verification.
2. Which code paths, configuration, schemas, migrations, runtime services, and tests can prove or disprove each claim.
3. Which independent workstreams need separate reviewers and why they cannot be safely bundled.
4. Which checks are read-only, which require local services, and which require owner or human approval.
5. What artifact will be saved for each reviewer and what evidence fields it must contain.

## Reviewer result contract

Each reviewer handoff must record: workstream, overall status, DONE claims, PARTIAL claims, NOT DONE claims, exact file:line or command evidence, commands actually executed, root causes, external or owner blockers, confidence, and limitations. Never treat a reviewer declaration as proof without parent verification.

## Files

One Markdown file per completed workstream, plus one reducer summary. Do not use these handoff files as the audit source of truth; use them only as portable evidence summaries. Parent verification remains authoritative.
