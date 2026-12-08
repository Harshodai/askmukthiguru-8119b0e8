-- REVERT: none. This permanently deletes the archived rows (owner decision 2026-12-08,
-- PR #133). Recreating the empty tables would restore nothing.

-- DPDP Art. 17: both archives hold per-user rows with no foreign key to auth.users, so
-- delete-my-account never erased them (account-erasure guard,
-- backend/tests/test_account_erasure_table_coverage_20261208.py).
--  * guru_core_memory_dedup_archive_20261119 (20261021000150): duplicate guru_core_memory rows
--    removed before the tenant unique index; the kept row is still live. 2 rows, 1 user.
--  * user_brain_keys_archive_20261119: created by hand on 2026-11-19 outside migrations. Vault
--    keys wrapped under a BRAIN_KEK that no longer exists, so they cannot be unwrapped; no vault
--    content was ever stored under them (lessons.md). 2 rows, 2 users. This supersedes the
--    "retain until owner decision" comment set by 20261120120100.

DROP TABLE IF EXISTS public.guru_core_memory_dedup_archive_20261119;
DROP TABLE IF EXISTS public.user_brain_keys_archive_20261119;
