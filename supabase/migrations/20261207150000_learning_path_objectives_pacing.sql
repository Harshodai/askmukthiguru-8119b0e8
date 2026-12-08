-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   ALTER TABLE public.learning_path_revisions DROP COLUMN IF EXISTS objectives,
--     DROP COLUMN IF EXISTS session_minutes, DROP COLUMN IF EXISTS sessions_per_week;
--   Reviewer-authored objectives and pacing are lost.

-- Row 26.7.2: reviewer-authored objectives and pacing. Nullable so revisions approved before
-- this migration stay valid; the API refuses NEW approvals without them. Bounds are mirrored
-- in services/learning_paths.py. Append-only table: columns are written at insert only.
ALTER TABLE public.learning_path_revisions
    ADD COLUMN objectives jsonb CHECK (objectives IS NULL OR jsonb_typeof(objectives) = 'array'),
    ADD COLUMN session_minutes integer CHECK (session_minutes IS NULL OR session_minutes BETWEEN 1 AND 240),
    ADD COLUMN sessions_per_week integer CHECK (sessions_per_week IS NULL OR sessions_per_week BETWEEN 1 AND 14);
