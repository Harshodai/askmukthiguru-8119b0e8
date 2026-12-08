# Historical dotenv review

Date: 2026-12-08. Scope: dotenv files found in git history by `scripts/security_audit.py` check ".env never committed to git". Values were never printed or written; this review used key names, lengths and shape only.

## Decision summary

| File | Commits in history | Secret-named keys (names only) | Classification | Decision |
|---|---|---|---|---|
| `backend/.env.optimized` | 7 (4 with secret-named keys) | `OPENROUTER_API_KEY` | Empty in every commit | Reviewed: no secret |
| `backend/.env.prod` | 4 (3 with secret-named keys) | `ANTHROPIC_API_KEY`, `BENCHMARK_SECRET`, `CSRF_SECRET`, `EMERGENT_LLM_KEY`, `JWT_SECRET`, `KRUTRIM_API_KEY`, `NEO4J_PASSWORD`, `OPENROUTER_API_KEY`, `REDIS_PASSWORD`, `SARVAM_API_KEY`, `SUPABASE_ANON_KEY`, `SUPABASE_KEY`, `SUPABASE_JWT_AUDIENCE` | Empty or template placeholders (`<...>`); `SUPABASE_JWT_AUDIENCE` is a non-credential audience string | Reviewed: no secret |
| `backend/.env.test` | 7 (4 with real-shaped `SARVAM_API_KEY`) | `SARVAM_API_KEY` | Real-shaped Sarvam key in 4 commits; empty in the others | Reviewed: owner confirmed the Sarvam key was rotated on 2026-12-08 |

Commits, from `git log --all -- <file>`:
- `backend/.env.optimized`: fd99874e2, ba4fec7fe, 9ea184205, d53aba3f4 (plus 3 commits without secret-named keys)
- `backend/.env.prod`: 245498e6d, 03641d7c6, 1b7858711 (plus 1 commit without secret-named keys)
- `backend/.env.test`: fd4cb0c71, d87d5b78c, fafeae0d4 (real-shaped); be0e93d92, cb7fd7bdc, 572620ba6 (empty)

## Files needing owner rotation

None from this review. No file has a real-shaped key other than the rotated Sarvam key.

## Limits of this review

- The check drops a reviewed file entirely (`REVIEWED_HISTORICAL_DOTENV` in `scripts/security_audit.py`). A future commit that adds a real key to a reviewed file will not re-fail the check. Re-review this document when a reviewed file gets a new commit.
- History was deliberately not rewritten. This is a public repository, so a history scrub cannot revoke a key that was already exposed. Rotation is the fix; a scrub would only remove the file from history.
