-- User-created assistant content is part of the account's personal data.
-- The account-deletion Edge Function removes owned assistants before Auth
-- deletion, but another authenticated INSERT can race between those calls.
-- Make the ownership relationship itself enforce deletion atomically. Rows
-- with created_by IS NULL (curated/shared assistants) are unaffected.
--
-- REVERT (review before use):
-- ALTER TABLE public.assistants DROP CONSTRAINT assistants_created_by_fkey;
-- ALTER TABLE public.assistants ADD CONSTRAINT assistants_created_by_fkey
--   FOREIGN KEY (created_by) REFERENCES auth.users(id) ON DELETE SET NULL;

BEGIN;

ALTER TABLE public.assistants
    DROP CONSTRAINT assistants_created_by_fkey,
    ADD CONSTRAINT assistants_created_by_fkey
        FOREIGN KEY (created_by)
        REFERENCES auth.users(id)
        ON DELETE CASCADE;

COMMIT;
