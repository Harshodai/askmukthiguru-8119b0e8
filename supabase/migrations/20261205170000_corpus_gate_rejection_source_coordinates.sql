-- REVERT: ALTER TABLE public.corpus_gate_rejections
--     DROP COLUMN IF EXISTS source_start_time_ms,
--     DROP COLUMN IF EXISTS source_end_time_ms;
-- Add source timing coordinates to rejection lineage when the rejected cue
-- carried exact integer milliseconds. Existing rejection rows remain NULL.
ALTER TABLE public.corpus_gate_rejections
    ADD COLUMN IF NOT EXISTS source_start_time_ms BIGINT,
    ADD COLUMN IF NOT EXISTS source_end_time_ms BIGINT;
