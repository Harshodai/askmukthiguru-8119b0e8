# Handoff 2026-12-08: Qdrant alias rollback ledger

PR #133 (`codex/first-person-delivery-withdrawal`, draft) moved the alias rollback ledger from a local file to the append-only Supabase table `public.governance_audit_ledger` (migration `20261208080000`, applied to prod `ozmjeuqbholoxypfxixb` on 2026-12-08).

## Decision: do not import the old file

- File: `~/mukthiguru_attribution_data/qdrant_alias_ledger.json`, 29 entries.
- Every entry is test residue: `brand_new_alias` -> `col_new` and `spiritual_wisdom_v1` -> `spiritual_wisdom_v2`, written every few minutes on 2026-09-25/26 by `backend/tests/test_qdrant_aliases.py` when it still used the real default path.
- Neither alias exists. Local Qdrant `/aliases` (read 2026-12-08) lists only `first_person` -> `first_person_v13_shadow`.
- The table is append-only (`service_role` has SELECT and INSERT only), so an imported fake row can never be removed by the app. Do not run `QdrantAliasManager().import_legacy_ledger_file(...)` on this file.
- Keep the file as-is for the record; delete it only if Harsha says so.

## State

| Item | State | Evidence |
| --- | --- | --- |
| Prod ledger rows | 0 | `select kind, count(*) from public.governance_audit_ledger group by kind` returned no rows, 2026-12-08 |
| Live alias `first_person` | points at `first_person_v13_shadow`, no ledger entry | Qdrant `/aliases` |
| Rollback of `first_person` | no ledger shortcut: needs an explicit `previous_collection` and a verified `promotion_packet` until a real swap is recorded | `QdrantAliasManager.rollback` (`_last_ledger_entry` returns None) |
| Tests writing to a real ledger | not possible now: tests inject a fake `ledger_client`; under pytest `default_client()` raises | `backend/tests/test_qdrant_aliases.py`, `backend/services/governance_ledger.py` |
| Hosted (Railway) Qdrant aliases | unknown, Railway stopped | not checked |

## Next steps

1. None required now. The next real promotion through `atomic_alias_swap` records the first entry; from then on rollback works.
2. If a rollback of `first_person` is needed before that, pass `previous_collection` explicitly with a verified `promotion_packet` (owner-approved), or use the documented posture rollback (root `CLAUDE.md` invariant 23). Never a ledger import.
3. When Railway resumes, read its Qdrant `/aliases` before the first promotion there; the same table serves both environments.

## Files

- `backend/services/governance_ledger.py`, `backend/services/qdrant_aliases.py`, `backend/services/corpus_takedown.py`
- `supabase/migrations/20261208080000_governance_audit_ledger.sql`
- `docs/engineering/GOAL_CLOSURE_TABLE_2026-12-06.md` section L, `docs/engineering/IMPLEMENTATION_MASTER_REGISTER.md`
- Lesson: `lessons.md` L-READ-LEGACY-STATE-BEFORE-IMPORTING-INTO-APPEND-ONLY-1
